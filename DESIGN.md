# RSI AI 服务化推理调优系统设计方案

> **阅读提示（2026-12-10）**：第 1–16 章为早期总体草案，第 17 章为已落地的 `msg` 核心通信与 `handlers.json` v2 规范；**最新已对齐的简化路线设计、模块高内聚/低耦合边界与起步/基线流程共识见第 19 章**，与前文冲突之处以第 17 章和第 19 章为准。**第 30 章是 2026-12-10 新增的 L7 证据层与自进化流程**：证据层只往 run 目录多写文件（不改流程分支），自进化是独立包 `src/rsi/evolve/`、独立命令 `python -m rsi.evolve`，不在调优主流程内。第 24 章起为现行状态机与运行时机制，**流程卡住之后的修复流程与修复账本见第 28 章**（配套技能 `skills/transaction/repair-flow`）。

## 1. 设计目标

构建一个可持续运行的推理调优框架。主 Agent、Python workflow、SE Agent 和 Exec Agent 通过持久化文件邮箱交换结构化消息，完成：

- 立项信息对齐并固化契约；
- 建立可复现的性能基线并采集 prof；
- 内环持续分析、提案、开发、评估和总结；
- 外环沉淀经验、限时等待人评并进入下一轮；
- 达标或人工停止；
- 经验经最终人评后才能进入 Git；
- 后续可接入 vLLM、不同硬件拓扑、评估工具和知识库实现。

首版设计的重点是核心控制框架，而不是一次实现所有后端。真实环境和模拟环境实现同一组接口，保证主流程无需随后端变化。

## 2. 核心设计原则

### 2.1 流程控制权与智能决策权分离

Python WorkflowEngine 独占以下权力：

- 状态流转与循环次数；
- 评估流程与 P50 计算；
- 提案是否有效；
- 是否更新或回滚基线；
- 是否达到停止条件；
- 经验是否具备 Git 发布资格。

Agent 负责：

- 主 Agent：与人对齐并生成立项契约；
- SE Agent：分析、提出提案、开发、声明精度风险、总结经验；
- Exec Agent：在受控执行器上完成环境和测试操作。

Agent 不得通过返回一段“成功”文本绕过评估器或人评门控。

### 2.2 一次实验是一笔事务

每轮内环都从明确的基线版本开始：

1. 记录基线版本、环境快照和代码/配置快照；
2. 创建独立实验上下文；
3. 开发并执行最终评估；
4. 有效且新 prof 采集成功后，原子提升为新基线；
5. 无效则恢复原基线环境；
6. 基础设施错误单独标记，不伪装成“优化无效”；
7. 无论优化是否有效，都形成实验记录和经验。

### 2.3 一切结论可追溯

性能数字必须能追溯到原始请求结果、评估配置、数据集版本、服务配置和日志。经验必须能追溯到产生它的实验，基线必须能追溯到前一版本和提案。

## 3. 总体模块架构

### 3.1 控制面

**WorkflowEngine、FileMailbox 与各角色 Runtime**

- 每个角色只有自己的持久化收件箱和独立未读游标；
- WorkflowEngine 消费 Completion、Command、Event 和会话消息，执行固定状态迁移并产生出站消息；
- MainAgentRuntime 消费 Action，负责用户交互、启动 subagent 和回答问题；
- SubagentRuntime 消费任务与答案，返回问题或 Completion；
- 事务边界、重试、超时和停止控制由 Python 固定实现；
- 运行状态、邮箱历史与未读游标均持久化，支持进程重启；
- 内环使用同一个 SE Agent Session，跨轮重新创建；
- 人类指令由主 Agent 结构化后投递到 workflow 邮箱；
- 不依赖具体模型、服务器或推理引擎，不存在 `next` 接口。

**Policy Engine**

首版提供固定策略，后续可替换：

- 提案选择策略：默认选择优先级最高的一个；
- 有效判定策略：精度门控、SLO 门控、QPS 提升；
- 停止策略：达到目标、人停、达到最大轮数；
- 评估预算：限制每轮中间评估次数和超时。

### 3.2 Agent 面

**MainAgentPort**

- 收集工程、环境、场景、约束和目标；
- 输出 Contract YAML；
- 契约冻结后，主流程不再依赖自然语言解析。

**SEAgentPort**

- `analyze`：输入当前基线、prof、历史经验和上一轮上下文；
- `propose`：输出多个结构化提案；
- `develop`：同一个 Agent 实例继续开发，可申请中间评估；
- `summarize`：分别输出执行经验与优化经验。

**ExecAgentPort**

- 将环境准备、服务启动、测试和 prof 采集任务转为受控执行计划；
- 不直接决定评估结论；
- 所有命令和产物通过执行后端留痕。

### 3.3 执行面

定义可插拔接口，而非在主流程里写死 vLLM 命令：

- `EnvironmentProvider`：容器、依赖、数据集、资源锁；
- `ServingBackend`：服务启动、健康检查、停止、配置与状态恢复；
- `BenchmarkBackend`：aiperf 性能测试；
- `AccuracyBackend`：evalscope 精度测试；
- `ProfilerBackend`：单并发和临界多并发 prof；
- `ArtifactStore`：日志、prof、评估原始结果和代码 diff。

首版优先实现 vLLM 适配器；单机、多卡和多机通过不同 EnvironmentProvider 扩展，不改变 WorkflowEngine。

### 3.4 数据面

- Contract Store：冻结的立项 YAML；
- Run Store：运行状态、实验、事件和停止信号；
- Baseline Store：不可变基线版本及当前指针；
- Knowledge Store：初始 skills 与本地经验；
- Review Store：人评任务、时限和最终结论；
- Git Publisher：只发布已接受经验；
- Event Bus：向 CLI、Web UI 和其他订阅者广播过程事件。

## 4. 状态机设计

### 4.1 状态列表

```text
CREATED
  -> INIT_ALIGNED
  -> BASELINE_PREPARING
  -> BASELINE_EVALUATING
  -> BASELINE_PROFILING
  -> INNER_ANALYZING
  -> INNER_PROPOSING
  -> INNER_DEVELOPING
  -> INNER_EVALUATING
  -> INNER_SUMMARIZING
  -> OUTER_REVIEWING
  -> INNER_ANALYZING / STOPPED
```

任何活动状态都可能进入：

- `FAILED`：不可恢复错误；
- `WAITING_RESOURCE`：资源暂不可用；
- `STOPPED`：人工停止或达到目标。

每个状态进入和离开时都持久化。恢复时根据已完成的幂等步骤继续，不依靠内存中的 Agent 文本判断进度。

### 4.2 立项阶段

1. 主 Agent 与人对齐并生成契约；
2. 校验契约并冻结版本；
3. Exec 创建环境；
4. 安装软件、准备数据集、启动服务可并行；
5. 固定评估器依次测试并发 1、4、8 及配置的后续并发；
6. 如果某并发已违反约束，默认停止继续增加并发，可配置补测；
7. 可选执行精度评估；
8. 采集单并发 prof；
9. 选择满足约束的最高并发采集多并发 prof；没有满足约束的并发时，使用最接近约束的已测并发并明确标记；
10. 保存基线版本和完整环境指纹。

### 4.3 内环阶段

1. 创建本轮 SE Agent，并加载匹配的知识；
2. 输入基线、prof、历史实验和未解决问题；
3. 输出顶层分析及多个结构化提案；
4. Python 策略选择一个提案；
5. SE 声明该提案是否可能影响精度；
6. 同一个 SE 实例开发，可申请有限次数的中间评估；
7. 最终评估必须经固定 EvaluationPipeline；
8. 根据结果更新基线或恢复环境；
9. 有效时先采集新 prof，再原子提升基线；
10. 总结执行经验和优化经验，二者分开存储。

### 4.4 外环阶段

1. 对经验和本轮证据做一致性检查；
2. 经验立即写入项目本地知识库，状态为 `pending_review`；
3. 创建带截止时间的 Review 任务；
4. 在时间窗口内接受或拒绝；
5. 超时只代表“允许下一轮”，不代表“人评通过”；
6. 下一轮可检索 pending 经验，但必须看到其未评审标记；
7. 只有 `accepted` 经验可以进入 Git；
8. `rejected` 经验保留审计记录，不再参与检索；
9. 外环结束后检查目标，再决定下一轮或停止。

## 5. 立项契约设计

示例仅定义结构，不限定具体服务器和版本：

```yaml
schema_version: 1
project:
  name: demo
  workdir: /path/to/project
environment:
  servers: []
  devices: []
  weights: /path/to/weights
  image: ""
  topology: auto
engine:
  name: vllm
  version: ""
  config: {}
scenario:
  isl: 1024
  osl: 128
  average_prefix_cache: 0.0
  dataset: ""
  seed: 42
constraints:
  ttft_p50_ms: 100
  tpot_p50_ms: 20
target:
  qps: 100
evaluation:
  concurrencies: [1, 4, 8]
  warmup_requests: 8
  repeats: 3
  min_qps_improvement_ratio: 0.03
  stop_after_slo_breach: true
  accuracy:
    enabled_by_default: false
    min_score: null
    max_drop_from_baseline: 0.01
execution:
  max_cycles: 20
  max_intermediate_evaluations: 2
  evaluation_timeout_seconds: 1800
review:
  window_seconds: 1800
  poll_interval_seconds: 5
knowledge:
  local_dir: .rsi/knowledge
  skill_dirs: []
  shared_repository: ""
```

### 5.1 契约指纹

保存两个指纹：

- `comparability_fingerprint`：模型、权重、硬件、镜像、引擎、场景、数据集、约束和评估方法；
- `run_policy_fingerprint`：循环次数、人评窗口等运行策略。

可用卡或服务资源变化时，记录新的环境快照。影响可比性的变化必须开启新的 baseline lineage，禁止和旧基线直接比较。

### 5.2 权重资产与量化

- `environment.weights` 是**基线的权重入口**（exp0 与每条 lineage 的起点），不是不可变资产锁：校验只要求非空，全流程没有任何地方拿实验实际使用的路径与它比对。
- 「能不能换权重」的唯一判据是 `optimization.allow_lossy`——量化必然改权重，所以允许量化就等于允许服务量化后的 checkpoint；把「换权重」当成契约违约是误读。
- 换权重属于有损改动，义务随之而来（是登记义务，不是禁令）：实验卡正文写清量化产物的 `path` 与 `sha256`；**要不要验证精度由 SE 的实验卡规定**（`may_affect_accuracy`），量化/换权重的卡 SE 应当写 true。
- 权重是 comparability fingerprint 的一员：换权重的实验必须另开 baseline lineage，或在同一 lineage 内比较，禁止与原始权重基线的 QPS 直接比。

## 6. 固定评估流程设计

### 6.1 输入与输出

输入：冻结契约、当前服务、当前基线（可选）、是否强制精度评估。

输出：

- 各并发、各重复轮次的原始结果；
- TTFT P50、TPOT P50、实际 QPS；
- 最佳有效并发及 goodput；
- 精度结果及是否执行；
- 结果状态与机器可读原因；
- 原始日志和产物引用。

### 6.2 P50 计算

- 由 Python 对原始请求样本计算 P50，不直接相信 Agent 或外部摘要；
- 每个并发执行配置的重复次数；
- 每轮结果独立保存，聚合策略首版采用中位数；
- 同一提案与基线使用相同数据集、随机种子和请求分布。

### 6.3 有效判定

默认策略：

```text
measurement_valid
AND accuracy_passed（如被要求）
AND 至少一个并发满足 TTFT/TPOT P50 约束
AND best_valid_qps >= baseline_best_valid_qps × (1 + 最小提升比例)
```

目标达成：

```text
至少一个并发满足全部硬约束
AND best_valid_qps >= target.qps
AND 必需的精度检查通过
```

结果分类：

- `EFFECTIVE`：满足有效判定；
- `INEFFECTIVE`：测量有效，但优化未达到接受条件；
- `INVALID`：测量不完整、缺少必需的精度结果等；
- `INFRA_ERROR`：服务、机器、工具或资源异常。

初始基线即使未达到 SLO 也允许保存，它是后续比较起点，不代表目标达成。

### 6.4 精度触发

- SE 在提案中显式声明 `may_affect_accuracy`；
- 量化、算子替换等提案应声明为 true；
- **精度要不要验证，由 SE 的实验卡规定**（`may_affect_accuracy`）；换用其它权重资产（量化产物）的卡同样必须声明为 true——允许换权重不等于允许不验精度就采纳；
- true 时最终评估强制运行 evalscope，缺失结果则判为 INVALID；
- 声明及理由进入审计记录；
- 契约仍可配置始终执行，或人工强制补测；
- 有历史基线精度时，检查最大允许下降；无基线精度时使用绝对最低分要求，若两者都没有，则记录结果但不虚构通过标准。

## 7. 基线与回滚设计

基线不是单个 QPS 数字，而是不可变快照：

```text
baseline_id / parent_id / lineage_id
contract 与 comparability fingerprint
代码版本、配置 diff、镜像和权重标识
硬件与服务拓扑快照
性能、精度与评估原始结果引用
单并发及多并发 prof 引用
来源 experiment_id / proposal_id
后端恢复所需的 opaque state
创建时间
```

Baselines 只追加版本，通过原子操作切换 `current` 指针。

- 提案无效：恢复 promotion 前的后端状态；
- prof 失败：保留实验结果和旧 current，记为 INFRA_ERROR；
- 进程崩溃：根据 run state 和实验事务记录决定继续、回滚或人工介入；
- 禁止在无效提案的环境上直接开始下一轮。

## 8. Agent 与后端扩展契约

### 8.1 SE 输入上下文

每轮包含：

- 冻结契约；
- 当前及上一基线；
- 顶层 prof 产物和可查询接口；
- 最近实验及其有效/无效原因；
- 检索到的 skills 和经验及其评审状态；
- 本轮资源、时间和中间评估预算。

### 8.2 提案结构

```yaml
title: ""
rationale: ""
expected_effect: ""
priority: 1
may_affect_accuracy: false
accuracy_rationale: ""
changes: {}
validation_plan: ""
rollback_hint: ""
```

`changes` 是后端解释的结构化数据，不是自由 shell。需要代码修改时，通过受控 Workspace 接口完成并保存 diff。

### 8.3 插件边界

框架通过注册表加载实现：

- `rsi.agents`：SE/Main/Exec Agent；
- `rsi.serving`：vLLM 等推理服务；
- `rsi.benchmarks`：aiperf；
- `rsi.accuracy`：evalscope；
- `rsi.profilers`：不同 prof 工具；
- `rsi.environments`：本地、SSH、容器及多机资源；
- `rsi.storage`：产物和知识库扩展。

插件只实现明确的数据接口，不重写主循环。

## 9. 知识库、人评和 Git 门控

### 9.1 知识分类

**初始 skills**

- 相对稳定的通用方法；
- 只读、带版本；
- 可包含 vLLM、性能分析和评估方法。

**执行经验**

- 环境准备、命令、工具使用、故障处理；
- 重点记录“怎样可靠完成”。

**优化经验**

- 模型/硬件/引擎适用条件；
- 提案、证据、有效或无效原因；
- 重点记录“什么优化在什么条件下有效”。

原始实验记录不可改写；经验是对记录的引用和总结。

### 9.2 经验状态机

```text
draft -> pending_review -> accepted
                      -> rejected
```

- pending：默认进入下一轮本地检索，明确显示未评审；
- accepted：可检索、可发布 Git；
- rejected：不可检索、不可发布，保留审计；
- 超时不会把 pending 自动改成 accepted。

GitPublisher 必须再次检查状态，不能仅依赖调用方承诺。发布操作只提交 accepted 项；push 与本地 commit 分离，避免误发外部仓库。

### 9.3 多项目共享

- 每条经验有唯一 ID、来源项目、适用条件和不可变内容版本；
- 共享仓库只接收 accepted 经验；
- 项目固定所使用的共享知识版本，显式更新，不因其他项目提交而自动改变当前运行；
- 本地评审状态与共享内容分离；
- 不依赖一个全局可变索引文件，减少多项目写入冲突。

## 10. 可视化与审计设计

采用 append-only Event Log，所有视图都是事件投影，不让 UI 直接修改内部状态。

核心事件：

```text
run_started / stage_entered / stage_exited
environment_task_started / environment_task_finished
evaluation_started / request_metrics_ready / evaluation_finished
profile_started / profile_finished
analysis_ready / proposals_ready / proposal_selected
development_progress / experiment_finished
baseline_promoted / baseline_restored
experience_created / review_requested / review_finished / review_timed_out
stop_requested / run_stopped / run_failed
```

每个事件包含 run、cycle、stage、时间、关联对象 ID 和结构化 payload。

首版视图：

- 总流程及当前阶段；
- 每步输入、动作、输出、耗时和状态；
- 当前基线与目标差距；
- 各提案及评估对比；
- GPU、服务和任务状态；
- 待人评、超时和 Git 发布资格；
- 原始日志和产物链接。

UI 只通过两个受控命令影响运行：提交 Review、请求 Stop。

## 11. 建议运行目录

```text
.rsi/
  runs/<run_id>/
    contract.yaml
    state.json
    events.jsonl
    report.html
    STOP
    experiments/<experiment_id>.json
    reviews/<review_id>.json
    baselines/
      current.json
      versions/<baseline_id>.json
    artifacts/
  knowledge/
    experiences/<experience_id>.md
    reviews/<experience_id>.json
```

知识 Markdown 保存给人阅读的内容，结构化元数据与实验引用由配套元数据维护。运行原始事件和经验文件分开，避免经验总结覆盖事实记录。

## 12. vLLM 后端落地结构

真实后端按以下顺序接入：

1. `VLLMServingBackend`：配置生成、启动、健康检查、停止和恢复；
2. `AIPerfBackend`：固定请求集、并发扫描、原始样本解析；
3. `EvalScopeBackend`：精度任务及结果解析；
4. `ProfilerBackend`：单/多并发采集及产物归档；
5. `SSHDockerEnvironment`：远程命令、容器和资源锁；
6. 多机拓扑 Provider：后续按同一接口扩展。

环境信息暂不全并不阻碍框架设计；这些后端通过契约补齐配置，主流程不需要修改。

## 13. 可靠性与安全边界

- 每轮开发使用独立 workspace、分支或配置快照；
- 远程命令通过受控 Runner，记录命令、退出码、stdout/stderr 和超时；
- 评估期间获取资源锁，避免其他任务污染结果；
- 每轮结束释放临时服务；异常时执行 best-effort cleanup；
- 人停是协作式停止：在当前受控步骤的安全边界停止，必要时终止测试进程；
- Agent 不能自行修改冻结契约、提高评估预算或发布 Git；
- 所有文件写入采用临时文件加原子替换，避免中断留下半个状态。

## 14. 实施分期与验收

### 阶段 A：核心框架

- Contract、状态机、Run/Experiment/Baseline 存储；
- EvaluationPipeline 和 P50 判定；
- SE/Exec/后端接口；
- 本地经验、人评超时、Git 状态门控；
- Event Log、CLI 和基础 HTML 报告；
- Simulation 后端跑通完整流程。

验收：模拟运行至少覆盖有效提案、无效提案回滚、精度强制评估、人评超时、拒绝后不可发布、达标停止和人停。

### 阶段 B：真实单机 vLLM

- 接入容器、服务、aiperf、prof；
- 完成真实基线和一次端到端调优；
- 校验环境指纹、产物和恢复能力。

### 阶段 C：完整人评与共享知识

- Review UI、GitPublisher、共享知识版本；
- 多项目检索和适用条件过滤；
- 经验撤回和审计。

### 阶段 D：多机与高级策略

- 多机资源、并行实验和调度；
- 更丰富的提案选择与统计判定；
- 更多推理引擎和 Prof 工具。

## 15. 建议默认决策

为避免框架过度发散，建议首版采用：

1. 一轮只正式实验一个提案，不并行争抢评估资源；
2. 无效提案必须恢复环境后再进入下一轮；
3. 新基线提升与新 prof 采集构成一个事务；
4. 人评超时只放行循环，不放行 Git；
5. pending 经验可在本项目下一轮使用，但不自动共享；
6. 初始有效策略使用“P50 硬约束 + goodput 提升”，后续再扩展其他策略；
7. 状态、事件、实验和基线先使用本地文件持久化，接口保留数据库实现空间；
8. 先用 Simulation 验证控制框架，再接真实 vLLM，避免把流程错误和环境错误混在一起。

## 16. 模块详细设计

### 16.1 模块分层与依赖规则

系统划分为五层：

| 层 | 模块 | 主要职责 |
|---|---|---|
| 接入层 | CLI、Web、人评接口 | 接收用户命令、展示状态，不包含业务判定 |
| 控制层 | Orchestration | 状态机、循环、实验事务、恢复、预算 |
| 领域层 | Evaluation、Baseline、Knowledge、Review | 固定评估和核心领域规则 |
| 端口层 | Agents、Execution、Storage Ports | 定义可替换能力的抽象接口 |
| 适配层 | vLLM、Simulation、SSH、Git、本地文件 | 实现端口，不修改主流程 |

依赖规则：

1. Domain 不依赖任何适配器、CLI 或 Web；
2. WorkflowEngine 只依赖 Domain 和 Ports；
3. Evaluation 不依赖 vLLM、aiperf 的具体命令；
4. 适配器可以依赖 Ports 和 Domain，不得反向控制 WorkflowEngine；
5. UI 只读取投影并提交命令，不能直接修改 Baseline、Experience 或 Run State；
6. 模块之间通过结构化对象交互，不通过自然语言文本传递关键状态。

### 16.2 建议 Python 工程结构

以下是逻辑模块边界，首版可以合并部分文件，但不应合并职责：

```text
src/rsi/
  domain/
    models.py             # 跨模块领域对象与 ID
    states.py             # Run/Experiment/Review 状态
    errors.py             # 领域错误分类
  contract/
    models.py             # 立项契约模型
    loader.py             # YAML 加载与 schema 校验
    fingerprint.py        # 可比性与运行策略指纹
  orchestration/
    runner.py             # 主状态机和内外环
    transitions.py        # 合法状态迁移
    experiment.py         # 实验事务
    recovery.py           #  checkpoint 恢复和异常协调
    policies.py           # 提案选择、停止和预算策略
  agents/
    ports.py              # Main/SE/Exec Agent 抽象
    context.py            # Agent 输入上下文
    session.py            # SE 会话生命周期和持久化
  execution/
    ports.py              # 环境、服务、命令和工作区接口
    executor.py           # 受控执行、并行准备和超时
    resources.py          # GPU/服务器资源锁
    workspace.py          # 实验工作区和快照
  evaluation/
    pipeline.py           # 固定评估入口
    sweep.py              # 并发扫描和重复测试
    metrics.py            # P50、QPS 和聚合计算
    decision.py           # 有效性与达标判定
    models.py             # 请求样本和评估结果
  baselines/
    models.py             # Baseline 与环境快照
    repository.py         # 不可变版本和 current 指针
    service.py            # 提升、回滚和 lineage 管理
  profiling/
    service.py            # prof 采集流程
    selector.py           # 单并发和临界多并发选择
  knowledge/
    models.py             # Skill、Experience、适用条件
    service.py            # 经验生成后入库和检索
    store.py              # 本地 Markdown 与元数据存储
    retrieval.py          # 项目、引擎、硬件和状态过滤
  review/
    models.py             # ReviewTask 与结论
    service.py            # 时间窗口、接受、拒绝和超时
    git_publisher.py      # accepted 状态的 Git 门控
  artifacts/
    ports.py              # 产物存储抽象
    local.py              # 本地产物实现
    manifest.py           # 日志、prof、diff 的清单和校验
  events/
    models.py             # 标准事件与序号
    recorder.py           # 追加事件和持久化
    bus.py                # 订阅和广播隔离
  visualization/
    projector.py          # 事件到运行视图的投影
    html.py               # 静态/实时 HTML 报告
    console.py            # CLI 进度显示
  plugins/
    registry.py           # 插件注册和解析
    loader.py             # entry point 动态加载
    compatibility.py      # 插件 API 版本检查
  adapters/
    simulation/           # 可控模拟后端
    vllm/                 # vLLM、aiperf、evalscope、prof
    ssh/                  # SSH 与 Docker 环境
    local/                # 本地文件、状态和 Git
  cli.py                  # run/resume/stop/review/publish/show
```

### 16.3 Domain：公共领域模型模块

**职责**

定义跨模块传递的稳定对象，不承载远程命令、文件格式或 UI 逻辑。

**核心对象**

- `RunContext`：一次完整运行；
- `CycleContext`：一轮内环和外环；
- `Experiment`：一次正式提案实验；
- `Proposal`：结构化优化提案；
- `EvaluationResult`：固定评估器输出；
- `Baseline`：不可变基线；
- `Experience`：执行或优化经验；
- `ReviewTask`：带截止时间的人评任务；
- `ArtifactRef`：日志、prof、diff 等产物引用。

**统一 ID 关系**

```text
run_id
  └─ cycle_id
      └─ experiment_id
          ├─ evaluation_id
          ├─ profile_id
          ├─ candidate_baseline_id
          └─ experience_id
              └─ review_id
```

所有模块通过这些 ID 关联，禁止复制一份无法同步的状态。例如 ReviewTask 只引用 experience_id，不复制经验正文。

### 16.4 Contract：立项契约模块

**入口**

- `load_and_validate(path)`；
- `freeze(contract)`；
- `comparability_fingerprint(contract, environment)`；
- `validate_transition(old_contract, new_contract)`。

**职责**

- YAML schema 和跨字段校验；
- 默认参数补全；
- 契约冻结及版本迁移；
- 判断两次评估是否可比；
- 区分目标/约束变化与运行策略变化。

**不负责**

- 启动服务；
- 解析 Agent 自然语言；
- 判断提案是否有效。

### 16.5 Orchestration：流程控制模块

这是唯一允许决定完整生命周期迁移的模块，但它不主动调用 Agent。

**核心组件**

`WorkflowEngine`

- 被动消费 Completion、Command 和需要影响流程的 Event；
- 决定立项、基线、内环、外环和停止的状态迁移；
- 只在状态实际变化时产生新的出站消息，空闲时不重复派发任务；
- 在每个步骤前后保存 checkpoint；
- 调用 Evaluation、Baseline、Knowledge、Review 的确定性领域逻辑；
- 处理人停、人评超时和最大轮数；
- 不负责读取邮箱、调度角色或转发普通问答。

**Agent 执行与调度（非核心）**

- 各角色自行决定常驻循环、事件唤醒或单次执行；
- 角色实现自行决定如何处理 Action、如何回答问题和是否请求用户；
- 主 Agent 与 subagent 的问答可直接写入对方邮箱，无需经过 workflow；
- 核心只保证消息可靠投递、格式校验和 workflow 状态迁移。

`FileMailbox`

- 每个角色使用 append-only `inbox.jsonl` 和原子更新的 `read_cursor.json`；
- 支持 nowait、wait、timeout、peek、history 和 unread_count；
- 以 message_id 在目标邮箱内去重；
- 使用操作系统文件锁协调多个进程，进程退出自动释放锁。

`StateMachine`

- 定义合法迁移；
- 拒绝非法迁移，例如未评估直接提升基线；
- 保存迁移原因和关联对象 ID。

`ExperimentTransaction`

- 固定 `begin -> develop -> evaluate -> profile -> commit/rollback`；
- 只允许最终评估触发 commit；
- 中间评估只返回数据，不改变 current baseline；
- 记录回滚是否成功。

`RecoveryManager`

- 根据 checkpoint 和事务状态恢复；
- 重建 Agent Session 上下文；
- 区分可重试、需回滚和需人工介入的错误。

`PolicyEngine`

- 从多个提案中选择一个；
- 限制每轮中间评估次数；
- 判断达标、人停和最大轮数；
- 策略可替换，但调用时机由 WorkflowEngine 固定。

### 16.6 Agents：业务层参考接口（非通用内核）

以下只是 RSI 业务实现可选的 Session 约束，不是核心框架要求，也不要求角色继承特定基类。

**参考接口**

```python
class SEAgentSession(Protocol):
    def analyze(self, context: AnalysisContext) -> Analysis: ...
    def propose(self, analysis: Analysis) -> list[Proposal]: ...
    def develop(
        self,
        context: DevelopmentContext,
        evaluator: IntermediateEvaluator,
    ) -> DevelopmentResult: ...
    def summarize(self, context: SummaryContext) -> ExperiencePair: ...
```

**会话规则**

- 每轮由 `SEAgentFactory` 创建一个 Session；
- 分析、提案、开发和总结使用同一 Session；
- 外环结束后 Session 关闭；
- Session 的消息、工具调用和关键结论持久化；
- 崩溃恢复时通过持久化记录重建上下文，不依赖进程内记忆。

**IntermediateEvaluator**

- 是正式 EvaluationPipeline 的受限代理；
- 消耗本轮评估预算；
- 返回与正式评估相同的数据结构；
- 明确标记 `intermediate=true`；
- 无 Baseline 提升权限。

### 16.7 Execution：受控执行模块

**端口拆分**

```python
EnvironmentProvider  # 容器、依赖、数据集、资源
ServingBackend       # 启动、健康检查、配置、停止、恢复
BenchmarkBackend     # 返回原始请求样本
AccuracyBackend      # 返回精度原始结果
ProfilerBackend      # 返回 prof 产物
CommandRunner        # 本地/远程命令与日志
Workspace            # 代码和配置快照、diff、恢复
```

**ExecutionFacade**

向 WorkflowEngine 提供较粗粒度操作，内部处理：

- 安装软件、准备数据集、启动服务并行；
- 服务健康检查和启动超时；
- 评估期间资源独占；
- 命令、退出码和日志留痕；
- 失败清理与后端状态恢复。

**边界**

BenchmarkBackend 只返回样本，不返回“有效”；ServingBackend 只返回服务状态，不返回“达标”。

### 16.8 Evaluation：固定评估模块

**内部流水线**

```text
EvaluationRequest
  -> SweepRunner
  -> BenchmarkBackend（原始样本）
  -> MetricCalculator（P50/QPS）
  -> AccuracyGate（按提案风险触发）
  -> DecisionPolicy（有效/无效/达标）
  -> EvaluationResult
```

**核心接口**

```python
class EvaluationPipeline:
    def evaluate(self, request: EvaluationRequest) -> EvaluationResult: ...
```

**组件职责**

- `SweepRunner`：并发顺序、重复次数、SLO breach 后停止；
- `MetricCalculator`：唯一允许计算正式 P50 和聚合 QPS 的位置；
- `AccuracyGate`：根据 SE 声明、契约和人工强制标记决定是否必须测试；
- `DecisionPolicy`：纯函数，不访问远程环境；
- `EvaluationResult`：同时保存机器结论和原始证据引用。

**结果分类**

`EFFECTIVE / INEFFECTIVE / INVALID / INFRA_ERROR`，并附原因码，例如：

- `QPS_IMPROVEMENT_TOO_SMALL`；
- `TTFT_P50_EXCEEDED`；
- `ACCURACY_REQUIRED_BUT_MISSING`；
- `ACCURACY_REGRESSION`；
- `BENCHMARK_INCOMPLETE`；
- `BACKEND_UNAVAILABLE`。

### 16.9 Baseline：基线管理模块

**核心接口**

- `create_initial(evaluation, profiles, environment)`；
- `promote(candidate, evaluation, profiles)`；
- `restore(baseline_id)`；
- `get_current(lineage_id)`；
- `assert_comparable(left, right)`。

**提升顺序**

```text
锁定 current
  -> 校验候选实验从 current 派生
  -> 校验 EFFECTIVE
  -> 校验 prof 和必需产物完整
  -> 写入新不可变 Baseline
  -> 原子切换 current
  -> 记录 baseline_promoted
  -> 解锁
```

如果写入或 prof 失败，旧 current 保持不变。多进程运行时，BaselineRepository 需要锁和 compare-and-swap 能力。

### 16.10 Profiling：Prof 采集模块

**职责**

- 采集单并发 prof；
- 从评估结果中选择临界多并发；
- 管理服务端和客户端采集同步；
- 保存产物 manifest、参数、时间范围和环境指纹；
- 将 prof 与产生它的 baseline/evaluation 绑定。

**边界**

Profiler 不选择优化提案，也不决定采集结果是否“有效”；它只保证产物完整性与关联关系。

### 16.11 Knowledge：知识库模块

**核心接口**

- `append_experience(pair, experiment_ref)`；
- `retrieve(query, allowed_statuses)`；
- `mark_reviewed(experience_id, decision)`；
- `load_skills(skill_refs)`。

**检索条件**

- 项目和共享范围；
- 引擎、模型、硬件和场景；
- 执行经验或优化经验；
- pending/accepted/rejected 状态；
- 知识版本和适用条件。

**返回内容**

不仅返回正文，还返回来源实验、有效/无效结果、评审状态和适用条件，防止 SE 把无效经验误当成推荐实践。

### 16.12 Review：人评与 Git 发布模块

**ReviewService**

- `request(experience_ids, window)`；
- `wait_until_decided_or_timeout(review_id)`；
- `accept(review_id, reviewer, comment)`；
- `reject(review_id, reviewer, comment)`；
- `list_pending()`。

**状态约束**

- 超时只返回 `REVIEW_TIMEOUT`，不修改经验为 accepted；
- 接受和拒绝记录 reviewer、时间和评论；
- 拒绝后 Knowledge 检索立即排除；
- 已被后续实验引用的 pending 经验若被拒绝，不删除历史，只增加审计事件。

**GitPublisher**

- 独立检查经验当前状态；
- 非 accepted 一律拒绝；
- 只复制不可变经验版本及元数据；
- commit 和 push 分开；
- 发布结果写回 publication 记录，不改写原始实验。

### 16.13 Artifacts：产物管理模块

**管理对象**

- aiperf/evalscope 原始输出；
- 请求级指标样本；
- 服务和 Agent 日志；
- 代码 patch、配置快照；
- prof 文件；
- 经验 Markdown 和发布元数据。

**ArtifactRef 字段**

`artifact_id / kind / uri / checksum / media_type / created_at / producer_id / metadata`。

大型 prof 不必存入 Run Store，Run Store 只保存引用和完整性信息。

### 16.14 Events：事件与审计模块

**EventRecorder**

- 为事件分配单调递增序号；
- 先持久化，再向订阅者广播；
- 订阅者异常不能中断主流程；
- 支持按 run、cycle、experiment 和时间查询。

**事件分类**

- 生命周期事件；
- 执行任务事件；
- 评估和 prof 事件；
- 提案和开发事件；
- 基线事务事件；
- 知识、人评和 Git 事件；
- 停止和异常事件。

关键业务写操作同时记录结构化事件，避免 UI 通过扫描日志猜状态。

### 16.15 Visualization：可视化模块

**RunProjector**

将 Run State 与 Event Log 转为统一 `RunView`：

- 当前阶段与进度；
- 每步时间线和产物；
- 当前基线、目标和差距；
- 提案对比；
- 经验、人评和发布状态；
- 资源与服务状态。

**ConsoleRenderer / HtmlRenderer / WebAPI**

均消费同一个 RunView，避免三种界面各自实现业务逻辑。首版 HTML 与 CLI 共用投影，Web 实时推送作为后续增强。

### 16.16 Plugins：插件管理模块

**插件描述**

每个插件声明：

- 名称、类型和版本；
- 支持的框架 API 版本；
- 实现的端口；
- 配置 schema；
- 所需能力和权限；
- 是否支持恢复、并发及多机。

**加载规则**

- 测试后端和真实后端使用同一注册路径；
- 启动时校验 API 和配置；
- 缺少能力时提前失败，例如后端不支持恢复却声明事务实验；
- 不在 WorkflowEngine 中通过 `if engine == "vllm"` 分支扩展功能。

### 16.17 一次内环的模块交互关系

```text
WorkflowEngine 状态变化 -> 返回 Action，由调用方投递到目标邮箱
目标角色自行读取并处理 Action
任意 subagent -> 直接投递 question 到所选回答者邮箱（可选，多次）
回答者 -> 直接投递 answer 到原 subagent 邮箱
任务执行者 -> 投递 Completion 到 workflow 邮箱
外部调度者读取 workflow 邮箱并调用 WorkflowEngine
WorkflowEngine -> MetricCalculator / DecisionPolicy
WorkflowEngine -> Baseline / Knowledge / Review 状态迁移
WorkflowEngine -> 返回下一 Action 或 Stop，由调用方投递
```

以上角色处理仅是一种业务实现示例，不属于核心。核心只规定消息和状态接口；workflow 内的状态迁移由 EventRecorder 留痕，UI 不参与调用链。

### 16.18 首版模块裁剪建议

**必须完整实现**

- Contract；
- Orchestration 与 ExperimentTransaction；
- Evaluation；
- Baseline；
- Knowledge 与 Review 状态规则；
- Events。

CLI、HTML Projection、Simulation 和角色 Runtime 都是可选外围实现，不属于核心交付。

**只定义端口并提供最小实现**

- Agent Session 持久化；
- ArtifactStore；
- PluginRegistry；
- GitPublisher；
- ResourceLock。

**首版不展开**

- 多机调度；
- 复杂 Web 推送；
- 向量知识检索；
- 多提案并行；
- 多种统计判定策略。

这样首版代码量可控，但评估、基线、人评和执行边界不会在后续扩展时被推翻。

## 17. 核心交互协议与策略模式

本节是核心控制方向的最终定义：所有角色通过文件邮箱交换消息，不存在 `next`。邮箱负责持久化投递和未读游标，策略负责格式校验，workflow 只处理影响流程的消息。角色会话、问答路由和执行循环均由外部实现。

### 17.1 统一消息信封

Action、Completion、Command、Event、TaskMessage 和 Direct 使用相同的信封字段。Direct 用于 `sendmsg.py --context` 这类自由上下文。传输层只校验通用信封，具体 payload 格式由消费者按 `message_type + payload_version` 校验：

```yaml
protocol_version: rsi.message.v1.0
message_id: 01...             # 当前消息唯一 ID
kind: ACTION                  # ACTION/COMPLETION/COMMAND/EVENT/TASK_MESSAGE/DIRECT
message_type: subagent.task   # 可扩展的信息类型
payload_version: 1
run_id: run-...
task_id: task-...             # 控制消息可为空
session_id: se-cycle-1...     # 非会话消息可为空
correlation_id: null          # 回答问题时引用 question message_id
causation_id: null            # 导致当前消息的上一条消息
sequence: 1                   # 会话内单调递增，非会话消息可为空
state_version: 4              # Action/Completion 用于乐观并发控制
actor: workflow               # 任意发送者标识，不限制角色集合
recipient: mainAgent
created_at: 2026-12-08T10:00:00Z
status: null                  # Completion 使用 succeeded/failed/cancelled
payload: {}
artifacts: []
extensions: {}                # 超时、优先级、幂等键、追踪等扩展信息
```

通用约束：

- `message_id` 全局唯一；相同 ID 和相同内容重复投递会去重，相同 ID 携带不同内容会被拒绝；
- `protocol_version` 管信封兼容，`payload_version` 管业务负载兼容；
- 同一协议主版本的新增可选字段由旧进程保留并忽略，更高主版本显式拒绝；
- `message_type + payload_version` 定位消费者侧交互策略；传输层不要求加载该策略；
- `correlation_id` 建立请求/响应关系；
- `causation_id` 建立审计链，标准 handler 输出必须引用输入消息；
- `task_id + session_id + sequence` 可供业务层关联和排序会话，核心不规定具体问答流程；
- payload 必须是 JSON 对象；消息默认最大 1 MiB，二进制和大型数据通过 `ArtifactRef` 引用；
- `ArtifactRef` 最小结构为 `kind + uri`，可附 `media_type / sha256 / size_bytes / extensions`；
- 消费者不识别的类型或 payload 版本必须显式报错，并可按永久失败进入死信。

### 17.2 Python 给主 Agent 的 Action

用户对齐示例：

```yaml
kind: ACTION
message_type: user.interaction
payload_version: 1
payload:
  interaction_kind: project.alignment
  title: 对齐立项信息
  questions:
    - field: environment.weights
      label: 模型权重位置
      required: true
  contract_draft: {}
  response_type: project.alignment.answer
```

Subagent 任务示例：

```yaml
kind: ACTION
message_type: subagent.task
payload_version: 1
task_id: task-analyze-1
session_id: se-cycle-1
payload:
  role: SE
  operation: analyze
  objective: 分析当前基线和 prof
  inputs:
    baseline_id: base-1
    prof_refs: []
  output_type: se.analysis
  allowed_tools: [prof.read, knowledge.search]
  budget:
    max_questions: 5
    timeout_seconds: 1800
```

### 17.3 主 Agent 提交 Completion

```yaml
kind: COMPLETION
message_type: subagent.task
payload_version: 1
correlation_id: 原Action message_id
task_id: task-analyze-1
session_id: se-cycle-1
state_version: 原Action state_version
status: succeeded
payload:
  output:
    summary: 顶层分析结论
    evidence_refs: []
  session_closed: false
```

workflow 只有在 task、session、state version 和 payload schema 都匹配时才消费 Completion。相同 `message_id` 的重复提交不重复迁移，而是重放该输入对应的持久化出站消息；稳定出站 ID 保证重放不会重复投递。

### 17.4 Subagent 向主 Agent 提问

```yaml
kind: TASK_MESSAGE
message_type: subagent.question
payload_version: 1
task_id: task-develop-1
session_id: se-cycle-1
sequence: 3
actor: se
recipient: mainAgent
payload:
  question_kind: missing_context
  target: mainAgent           # mainAgent 或 user
  question: 当前服务是否允许重启？
  context_refs: []
  response_type: service.restart.answer
  response_schema:
    required: [allowed]
    properties:
      allowed: boolean
      reason: string
```

主 Agent 回答：

```yaml
kind: TASK_MESSAGE
message_type: subagent.answer
payload_version: 1
task_id: task-develop-1
session_id: se-cycle-1
sequence: 4
correlation_id: 原question message_id
actor: mainAgent
recipient: se
payload:
  answer:
    allowed: false
    reason: 当前正在执行正式评估
  source: mainAgent           # mainAgent 或 user
  answer_refs: []
```

`target` 和 `source` 都是开放字符串。一种业务实现可以让主 Agent 在 `target=user` 时先向用户提问，再回复 subagent；也可以采用其他路由。核心不设置 WAITING_ANSWER 状态，也不阻止任务完成，这些规则由具体业务流程自行实现。

### 17.5 人类流程指令

```yaml
kind: COMMAND
message_type: run.stop
payload_version: 1
actor: user
recipient: workflow
payload:
  reason: 人工停止
  cancel_running_task: true
extensions:
  idempotency_key: user-stop-20261208-01
```

首版命令类型包括 `run.stop`、`run.pause`、`run.resume`、`environment.change`、`target.change` 和 `review.submit`。命令直接写入 workflow 邮箱，停止无需等待长任务自然完成。

### 17.6 两层策略模式

**PayloadStrategy：信息格式策略**

```python
class InteractionStrategy(Protocol):
    message_type: str
    payload_version: int

    def validate(self, message: MessageEnvelope) -> None: ...
    def normalize(self, message: MessageEnvelope) -> MessageEnvelope: ...
```

负责不同信息类型、版本和 Action/Completion/TaskMessage 的校验及规范化。新增 `review.experience`、`environment.confirm` 等类型只注册新策略，不修改信封和状态机。

**角色处理策略（非核心）**

具体角色可以自行实现 ActionHandler、QuestionResolver 或其他策略，但这些属于角色实现或业务流程插件，不进入文件邮箱与协议内核。核心不要求角色采用特定类名、继承关系或消息循环。

`response_schema` 只是问答消息的可选格式元数据；是否执行跨消息的关联校验、何时允许完成任务，由具体业务流程决定，不通过核心 ConversationService 固化。

### 17.7 注册与版本兼容

- 内置策略与外部插件都通过 `InteractionRegistry` 注册；
- 传输层不调用 `InteractionRegistry`；只有理解消息类型的消费者才做严格 payload 校验；
- 插件加载是显式选项 `default_registry(load_plugins=True)`，默认不加载环境中的任意 entry point；
- 相同类型和版本默认禁止覆盖；
- 旧版本策略可并存，由 `payload_version` 选择；
- 角色侧处理策略与 InteractionStrategy 解耦，同一 `user.interaction` 可以承载多种用户信息格式；
- 核心状态机通过统一 `handle(message) -> list[MessageEnvelope]` 入口按 `kind` 路由，不暴露不断增长的公开处理方法。

### 17.8 文件邮箱布局与可靠消费

```text
.rsi/mailbox/
  <namespace>/             # 可选；按项目或环境隔离，不按 run_id 隔离
    mainAgent/
      inbox.jsonl          # 只追加的 MessageEnvelope，每行一条
      read_cursor.json     # position + byte offset + 乱序已确认 ID，原子替换
      index/<bucket>.jsonl # message_id → 内容 sha256 的去重索引，按 ID 哈希分 256 桶
      attempts.json        # 未读消息的处理次数和最近错误
      dead_letter.jsonl    # 永久失败消息、原因、handler、attempt、rejected_at
      handler.log          # detached handler 的标准输出与错误
      .mailbox.lock        # 操作系统文件锁
    workflow/
      ...
```

`FileMailbox` 提供明确的消费语义：

```python
send(message) -> bool
peek(role, limit=None, wait=False, timeout=None, run_id=None, on_invalid="dead_letter")
consume(role, limit=None, wait=False, timeout=None, run_id=None, on_invalid="dead_letter")
acknowledge(role, message_id) -> None
record_attempt(role, message_id, error=None) -> int
reject(role, message_id | None, reason, handler=None) -> DeadLetter
rebuild_index(role) -> int
```

**游标与性能**

- 游标同时记录记录序号 `position` 和字节偏移 `offset`；读取未读消息时直接 `seek(offset)`，不再反序列化整个 `inbox.jsonl`。
- `wait` 轮询先比较 `inbox.jsonl` 的文件大小，未增长时直接休眠，不取锁也不读文件。
- `send` 的去重不再扫描全部历史消息，而是查询按 `message_id` 哈希分桶的小索引；索引丢失或损坏时自动从 inbox 重建，也可显式 `rebuild_index(role)`。
- 旧版只含 `position` 的游标文件会被自动换算成 offset，无需迁移脚本。
- 压测逐请求样本、prof、大段上下文等大 payload 必须走 `artifacts` 引用，禁止塞进信封（默认单条上限 1 MiB）。

**消费语义**

- `peek` 不移动游标，是可靠处理的标准入口；`consume` 读取即推进，只适合允许丢失的简单读取。
- 可靠角色采用 `peek(limit=1) → process → send outbound → ack`。
- 可重试失败不 ack，消息留在队首；永久失败使用 `reject` 进入死信并推进游标。
- 读路径逐条解析：坏记录（非法信封或损坏 JSON）默认写入死信并推进游标，不再让整批读取失败；`on_invalid="raise"` 保留严格模式，抛出 `InvalidMessageError`。
- 坏记录只有在它之前没有被保留的未读消息时才会被死信，避免跳过尚未消费的有效消息。
- `run_id` 过滤只返回指定 run 的未读消息且不推进游标，用于多 run 共用邮箱时避免串台。
- 确认顺序：**同一 run 内必须按邮箱顺序确认**（保证因果序），**不同 run 之间允许乱序确认**，这样一个停滞的 run 不会堵住另一个 run；乱序确认记录在游标的 `acked` 列表中。
- 重复确认已处理的消息是幂等空操作。
- 同一邮箱的 `message_id` 去重；同 ID 不同内容会报错，不静默覆盖。
- namespace 是项目/环境隔离维度；同一项目的多个 run 仍共享角色邮箱，由信封 `run_id` 区分。

**角色名规则**

协议层与邮箱层共用 `validate_role_name`：允许 Unicode 字母、数字、下划线、点和连字符（中文角色名可用），拒绝空串、超过 128 字符、路径分隔符、控制字符、首尾点以及 Windows 保留设备名。信封的 `actor` 与 `recipient` 必须非空；`recipient` 额外允许广播标记 `*`（只用于状态事件，不会投递给邮箱）。

命令示例：

```bash
python sendmsg.py --to mainAgent --context "请说明当前运行状态"
python sendmsg.py --file envelope.json
cat envelope.json | python sendmsg.py --file -
python readmsg.py mainAgent nowait --limit 1          # 默认 peek，不推进游标
python readmsg.py mainAgent wait --limit 1 --timeout 30
python readmsg.py mainAgent nowait --run-id run-1     # 只看某个 run
python readmsg.py mainAgent nowait --consume          # 读取即推进
python readmsg.py mainAgent nowait --strict           # 遇坏记录直接失败
python ackmsg.py mainAgent <message_id>
python ackmsg.py mainAgent <message_id> --reject --reason "invalid payload"
python ackmsg.py mainAgent --reject-head --reason "invalid envelope"
```

`readmsg` 默认 peek，读取不会推进游标，因此读到消息后崩溃不会丢消息；需要「读即消费」时显式传 `--consume`。默认容错模式下被死信的坏记录会在 stderr 报告 `evicted_invalid` 数量和死信文件路径。

结构化文件模式只按信封 `recipient` 投递；同时传 `--to` 时必须与信封一致，不允许静默路由覆盖。

### 17.9 角色调度边界

核心不提供角色消息循环。每个角色可以独立选择常驻轮询、阻塞读取、事件唤醒或由人工触发；这些差异不会改变消息格式、邮箱布局或 workflow 的状态迁移接口。

主 Agent 不读取 workflow 状态文件，workflow 不读取 subagent 进程内存。问题、答案和 Completion 全部通过邮箱传输；普通问答可以点对点发送，只有需要改变流程状态的消息才发送给 workflow。

当前 RSI 业务流程需要协调者、执行者和优化者三类能力，但具体邮箱名称由契约配置，不绑定固定角色：

```yaml
roles:
  coordinator: mainAgent
  executor: EXEC
  optimizer: SE
```

这些名称可以替换为任意合法邮箱标识。更多角色通过消息类型和业务流程扩展，不需要修改 FileMailbox 或 MessageEnvelope。

### 17.10 统一消息总线与落盘后的 handler 触发

所有发送路径（CLI、`sendmsg.py`、handler 出站、workflow 投递）统一经过 `MessageBus`。核心只有一条发送语义：**先落盘，再按接收方完整名字查询注册表并触发**。注册表以完整接收方名字为 key，不根据名称是否包含 `Agent` 推断，也不在发送命令中写死 workflow：

```json
{
  "version": 2,
  "handlers": {
    "workflow": {
      "entrypoint": "rsi.workflow_handler:handle",
      "settings": {
        "runs_root": ".rsi/runs",
        "knowledge_root": ".rsi/knowledge",
        "load_plugins": false
      },
      "timeout": 300,
      "max_attempts": 5,
      "mode": "sync"
    }
  }
}
```

默认配置文件为项目根目录的 `handlers.json`，可通过 `--handlers <path>` 替换。配置是 `version: 2`，只接受 `package.module:function` 形式的 `entrypoint`、`settings` 对象、正数 `timeout`、正整数 `max_attempts`（默认 5）和 `mode`（`sync` 默认 / `detached`）；`version: 1` 的旧 `module/args` 配置视为无效。

未注册接收方只接收持久化消息，由外部 Agent 或其他消费者自行读取；已注册接收方由 `python -m rsi.handler_worker` 启动一次性进程。`sync` 模式下发送端等待该进程退出，因此能报告处理失败，但不意味着 handler 常驻。

**长耗时执行器用 `detached`**：压测、构建、evalscope 这类可能超过 `timeout` 的模块应注册为 `mode: detached`。发送端立即返回（`triggered=true`、`reason=detached`），worker 在后台运行并把输出写入 `<role>/handler.log`。邮箱仍然持久：detached worker 崩溃时消息保持未读，下一次发送到该接收方会重新触发。毫秒级状态流转模块（如 `WorkflowEngine`）应保持 `sync`，这样发送方能立刻拿到处理结果。

#### 标准 handler 契约

handler 只负责业务，不负责消费、ack 或投递：

```python
def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    ...
    return HandlerResult(outbound=[context.outbound(item, key="0:SE:action")])
```

- `HandlerResult.disposition` 取 `ack` / `retry` / `reject`；`reject` 必须带 `reason`，消息进入死信。
- 抛出 `PermanentMessageError` 等价于 reject；其他异常等价于 retry，消息保持未读。
- `HandlerContext` 提供 `bus`、`mailbox`、`recipient`、`source`、`settings`、`config_file`、`attempt`。
- `context.outbound(message, key)` 生成重放稳定的出站消息：`message_id = sha256(source.message_id + key)`，`causation_id` 指向来源，`created_at` 继承来源，并写入 `extensions.handler_key`。worker 会校验这三点，绕过 `context.outbound` 构造的出站消息会被拒绝。
- 稳定 ID 让 handler 重试或重复输入时出站消息可被邮箱去重，从而实现至少一次投递下的幂等。

#### 处理语义

```text
MessageBus.send
  -> FileMailbox.send（校验信封 + append + fsync）
  -> 按 recipient 完整名字查 PostSendRegistry（懒加载）
  -> 未注册：仅投递，返回 reason=recipient_not_registered
  -> 已注册：启动 rsi.handler_worker
       -> 持文件锁 peek(limit=1)
       -> record_attempt
       -> entrypoint handle(message, context)
       -> 校验稳定 outbound -> MessageBus 发送
       -> ack / retry / reject（reject 写 dead_letter.jsonl）
       -> 队列清空后退出
```

- 注册表懒加载：即使 `handlers.json` 无效，消息也已落盘，发送方收到 `DeliveryError` 但 `delivered=true`，消息不会丢。
- 同一邮箱的 invocation 由操作系统文件锁串行化；后到的触发会等待，已进入 worker 的循环会清空当前未读消息。
- 调用链通过 `RSI_ACTIVE_RECIPIENTS` 传递活动接收方集合，避免自我调用或循环调用造成死锁；祖先 worker 会继续处理后来到达的消息。
- handler 失败时 worker 返回非零，消息保持未读且 `attempts.json` 记录尝试次数；同一文件重发不会重复追加，却会再次触发处理。
- 超过 `max_attempts` 的消息自动写入死信并推进游标，队头毒消息不会无限阻塞后续消息（包括人工急停指令）。
- 非法信封或损坏 JSON 由邮箱读取时自动死信，worker 不需要特殊处理。
- 该机制只负责非驻留 Python handler 的触发，不注册或调度 Agent 角色，也不规定 Agent 如何循环。

#### 明确不实现：async handler

当前版本只支持同步一次性 worker（`sync`）和后台一次性 worker（`detached`）。真正的 async handler 需要持久化 dispatch 状态与 reconcile 机制来保证崩溃恢复后的投递语义，留待后续版本设计，不在首版范围内。

#### 已知边界

- **单消费者假设**：邮箱没有租约或认领机制，两个消费者同时 `peek` 同一角色会拿到同一批消息。RSI 当前是「一个角色一个消费者」，若将来需要多消费者竞争同一邮箱，需要补充 claim/lease 设计。
- **无身份边界**：`sendmsg.py --from` 可以任意填写，能执行 shell 的角色可以伪造 `actor` 或直接改写 `.rsi/mailbox/`。早期内部信任模式下可接受；若将来要求「评估不可被优化者绕过」，需要在邮箱层引入权限或令牌，或把 workflow 邮箱放到受控通道后面。
- **急停没有独立优先通道**：人工 `run.stop` 仍走普通队列。`max_attempts` 保证了队头毒消息会在有限次尝试后被死信，因此阻塞是有界的；若需要即时抢占，需要为控制指令单独设计控制邮箱。
- **去重索引是「先 inbox 后 index」**：进程在两次 fsync 之间崩溃时，索引可能缺少一条记录，此时重发同一 `message_id` 会追加重复消息。稳定输出 ID 与 workflow 的响应重放保证重复消息不会造成重复状态迁移；需要严格去重时调用 `rebuild_index(role)`。

## 18. 核心首版实现映射

当前实现聚焦核心框架，不包含真实 vLLM 远程适配器：

| 实现文件 | 对应模块 |
|---|---|
| `src/rsi/messages.py` | 角色无关的统一信封、协议版本兼容、ArtifactRef、角色名规则、InteractionStrategy、InteractionRegistry |
| `src/rsi/mailbox.py` | 任意名称邮箱、namespace、offset 游标、分桶去重索引、peek/consume、limit、run 过滤、ack/reject、attempt、死信 |
| `src/rsi/handler.py` | 标准 handler 契约：HandlerResult、HandlerContext、stable_message_id |
| `src/rsi/post_send.py` | MessageBus 统一发送门面、PostSendRegistry 注册表、DeliveryReceipt、sync/detached 触发 |
| `src/rsi/handler_worker.py` | 一次性通用 worker：持锁、消费、校验出站、投递、ack/retry/reject、max_attempts 兜底 |
| `src/rsi/workflow.py` | 统一 `handle(message) -> list[MessageEnvelope]`、RSI 状态迁移、重复输入重放 |
| `src/rsi/workflow_handler.py` | workflow 的标准 handler entrypoint，settings 解析相对路径 |
| `src/rsi/state.py` | 内存/文件 Repository、原子状态、响应重放记录、读路径持锁、操作系统文件锁和事件 |
| `src/rsi/evaluation.py` | 原始样本 P50、精度门控、有效与达标判定 |
| `src/rsi/knowledge.py` | 经验 Markdown、人评状态和 GitPublisher |
| `src/rsi/report.py` | 可选的运行状态和事件 HTML 投影 |
| `src/rsi/cli.py` | create/command/review/publish/show/report 管理入口（无 process，统一走 MessageBus） |
| `src/rsi/message_cli.py` | readmsg / sendmsg / ackmsg 的 argparse 实现 |
| `handlers.json` | 接收方完整名字到 entrypoint/settings/timeout 的 v2 注册配置 |
| `readmsg.py` / `sendmsg.py` / `ackmsg.py` | 独立邮箱读取、发送与处理确认入口 |
| `schemas/message.schema.json` | 跨进程、跨语言消息信封 JSON Schema |
| `examples/messages/` | 可选的 subagent 问题与回答格式样例 |

创建运行并投递第一条 Action：

```bash
python run_rsi.py create --contract examples/project.yaml
```

外部角色只需执行 `readmsg.py` 与 `sendmsg.py`，不需要导入 workflow：

```text
workflow 投递 Action -> 接收角色自行读取并处理
任意角色提问 -> 直接写入目标角色邮箱 -> 目标角色直接回复
任务 Completion -> workflow 邮箱 -> 按名字启动已注册的 handler entrypoint 消费
```

新增一种信息格式只需：

1. 定义 `message_type` 和 `payload_version`；
2. 实现或声明一个 `InteractionStrategy`；
3. 注册到 `InteractionRegistry`（默认 `default_registry(load_plugins=False)`，插件需显式开启）；
4. 由需要使用该消息的角色或业务流程实现处理逻辑。

核心不注册 Agent 角色的业务处理函数，不保存额外问答副本，也不要求新增角色修改协议或邮箱代码。非驻留 Python handler 只通过接收方名字注册 entrypoint，与消息格式策略相互独立。

当前 YAML 解析器是无第三方依赖的安全子集，支持立项契约所需的映射、列表、标量和 JSON；复杂 YAML 特性应通过后续替换完整解析器扩展，不影响核心协议。

---

## 19. 简化路线设计共识（2026-12-08 对齐基线）

本节汇总当前已对齐的简化路线核心架构、高内聚/低耦合模块边界、起步与基线流程，以及单实验留痕规范。未在本节明确对齐的后续阶段（内环详细步骤、外环详细流转、SE Agent 实现、可视化等）暂不预设实现细节。

### 19.1 总体路线与演进预留

- **主干闭环**：`立项 → [内环 → 外环] 循环 → 停止`。
- **核心角色与目标**：核心优化角色为 **SE**，核心优化目标为**单卡 QPS**（在 TTFT / TPOT 等约束内）。
- **向重型治理演进的 3 个预留口子**：
  1. 正式评估只认冻结产物（快照/目录留痕）；
  2. 每步状态与关键事件原子落盘；
  3. **初始基线（`baseline`）与当前最优（`champion`）分开保存**，不覆盖初始参照。

### 19.2 所有 Agent 的统一结构（两块前置）

每个 Agent 的前置上下文严格分成两块，且**每个角色只维护一份 `SKILL.md`**（不碎拆为多个子 skill）：

1. **知识库（只读参考，不驱动动作）**：静态背景、工具/协议用法、领域知识与历史经验。
   - 公共知识层全角色共享：`skills/shared/rsi-messaging/SKILL.md`（`msg` 邮箱收发与信封规范）、`skills/shared/rsi-overview/SKILL.md`（RSI 全局背景概览）。
   - 完整 RSI 业务主流程可以作为只读背景放入知识库供沟通/答疑参考，**严禁**写入主 Agent 的「自己的业务流程」。
2. **自己的业务流程（行为边界）**：只定义本角色「收到什么消息/任务做什么动作、回传什么结果」。

### 19.3 职责边界与通信铁律

- **流程控制权独占于 Python `workflow`**：阶段流转、契约固化、有效判定、基线（`champion`）更新、停止条件全归 `workflow`。
- **主 Agent 业务无关**：不定义也不推进业务阶段，只做人机交互代理、subAgent 调度与生命周期管理、人类即时干预转 `COMMAND` 的协调网关。
- **两条通信铁律**：
  1. **调用任何非驻留 Python 模块（`workflow` / `eval` / `experience` 等）** → 统一走 **`msg` 文件邮箱 + `handlers.json` v2 注册**（短耗时状态流转/经验落盘用 `mode: "sync"`；长耗时压测/精度/prof 用 `mode: "detached"`，详见 §17.10）；
  2. **`MainAgent ↔ subAgent` 交互** → 直接交互，**不走 `msg` 系统**。

### 19.4 核心模块高内聚 / 低耦合分工（零直接 import）

**核心原则：谁的数据谁管，模块间只通过 `msg` 接口协作，不互相 import 内部存储或读写对方内部文件。**

| 模块 | 类型 | 唯一核心职责 | 明确不管什么 |
|---|---|---|---|
| **`workflow`** | Python 模块（`sync`） | 管宏观状态流转、保存 `contract.yaml`、分配实验号、派发任务、做有效/达标裁决、维护初始基线与 `champion`、管停止条件 | 不碰 `eval_env.yaml`（也不透传给 `EXEC`）、不直接读写 `experiences/*.md`、不管压测怎么跑 |
| **`eval`** | Python 模块（`detached`） | 自管测压环境配置 `eval_env.yaml`（提供 `eval.env_save` / `eval.env_get` 等 `msg` 接口）；**严格作为场景无关的原子执行器**，按调用方显式传入的参数（端口、具体并发、`ISL/OSL/APC`、数据集、输出目录）执行单次 `perf`（`aiperf`）/ `accuracy`（`evalscope`）/ `prof` 并返回实测结果 | **不读 `contract.yaml`**、不管测试场景与并发探测策略、不做「有效/达标/更新基线」业务裁决（确保后续随时补测指定并发或换场景不受限） |
| **`experience`** | Python 模块（`sync`） | 统一接收任意角色/阶段发来的经验（执行经验、优化经验等按 `kind` 分目录落盘 Markdown），提供查询检索与评审状态变更（`experience.submit / list / review`），作为外环输入；默认当次循环自动加入，除非人评明确拒绝 | 不管经验是谁在哪一步产生的，不参与流程状态机决策；谁有经验谁直接发 `msg` 给 `experience` |
| **`eval_init-agent`** | subAgent | 一次性准备 `eval` 所需的测压端环境：问清用户测压端问题、备容器、装 `aiperf` 与 `evalscope`、准备数据集并实测核验 → **直接发 `msg`（`eval.env_save`）给 `eval` 保存**；有执行坑发 `msg` 给 `experience`；向 `MainAgent` 回报就绪 | 不管被测推理服务、不管业务调优目标 |
| **`exec-agent`** | subAgent | 管被测推理服务侧现场落地与留痕：向 `experience` 查历史执行避坑 → 按单实验目录规范建目录并启停被测服务 → **掌握测试场景与探测策略**（如基线从 `1 → 4 → 8 → ...` 探至超约束、按契约/可选确定精度数据集、挑单并发与贴近约束多并发）并显式传参依次发 `msg` 调 `eval` → 写 `RESULT.md`，有坑发 `msg` 给 `experience` → 回报 `MainAgent` | 不管 `aiperf`/`evalscope` 内部实现、不管 `eval_env.yaml` 结构、不裁决全局基线是否更新 |

- **不设 `tools/` 脚本库**：可复用的评估与采集动作统一收口进 Python `eval` 模块，不额外维护散落工具库。

### 19.5 已对齐的起步与基线流程（先串行）

1. **确定工作目录（`start --workdir`，不再有 `SELECT_WORKDIR` 交互）**
   - 主 Agent 先问用户工作目录（复用已有 `existing` / 新建 `new`），目录不存在则先建，再 `python -m rsi.flow start --workdir <workdir>`。
   - run 的**全部状态**写在 `<workdir>/.rsi/` 下：`flow_runs/<run_id>/state.json`（账本与 incident）、`mailbox/<角色>/`（inbox、游标、index、attempts、死信）与 driver 游标。**代码仓库不存任何状态**；唯一留在仓库的是共享经验库 `skills/knowledge/experience-library`。
   - `handlers.json` 是代码级配置，留在仓库根，**不再携带 `runs_root`**：状态根由 `--workdir` 推导并通过 `RSI_FLOW_RUNS_ROOT` / `RSI_MAILBOX_ROOT` 传给 handler worker 子进程；`readmsg.py` / `ackmsg.py` / `sendmsg.py` 的 `--root` 无默认值，必须显式给（或设 `RSI_MAILBOX_ROOT`）。
   - `start` 自己扫描工作目录（最多 50 项、读 `contract.yaml`），判定 `workspace_mode` / `existing_files` / `existing_contract`；`contract.yaml` 读不出来时记 `existing_contract_error` 交给 SE 告知用户，不猜内容。run 直接从 `ALIGN_CONTRACT` 开始。
2. **`ALIGN_CONTRACT`（SE 对齐并保存契约）**
   - 主 Agent 拉起 **SE subAgent**（前置 = `SE 知识库 + 对齐流程`）：若为 `existing` 目录先查看目录已有内容与已有 `contract.yaml`（只对齐缺项，不从头重来），若为 `new` 目录则从头开始；有未对齐项时经主 Agent 与人类对齐，完成后将结构化契约回传 `workflow` 固化为 `<workdir>/contract.yaml`。
   - **立项契约覆盖 SE 所需全部核心项**：
     - 目标与口径：`scenario(isl / osl / average_prefix_cache / dataset / seed)`、`constraints(ttft_ms / tpot_ms / percentile)`、`target(qps_per_card)`；
     - 优化与精度边界：`optimization(allowed_surfaces / allow_lossy / allow_spec_decode / forbidden)`、`accuracy(enabled / dataset / max_drop)`；
     - 工程与环境入口：`project(name / code_path)`、`environment(servers / devices / weights / image / extra_assets)`、`engine(name / version / start_cmd / config)`；
     - 运行控制与备注：`execution(max_cycles)`、`notes`、`extra`。
   - 机器可自行探测的硬件/模型细节开局不问用户，**但探测有边界**：只在 `workdir` 本身与任务书/契约明确给出的目标机器与路径上探测（`npu-smi info`、显存、框架版本、镜像名、权重路径是否存在）；不列父目录、不按名字跨目录搜索、不读兄弟项目或上一轮项目目录。边界内探测不到就问人，不扩大搜索范围；身份与口径类（模型是哪套、权重路径、ISL/OSL/APC、目标 QPS、卡数、阈值）必须由人确认。
3. **`EVAL_INIT`（准备测压端环境，串行）**
   - 拉起 `eval_init-agent` 检查/准备测压端容器、`aiperf`、`evalscope` 和测试数据集，验证通过后直接发 `eval.env_save` 给 `eval` 持久化 `<workdir>/eval_env.yaml`。
4. **`BASELINE`（基线测试与采 prof，串行）**
   - `workflow` 分配 `exp0`（`base_exp_dir = None`），拉起 `EXEC Agent` 建目录、启动被测推理服务，按基线策略依次调 `eval`：
     - 性能：从并发 `1 → 4 → 8` 起步，未超约束则继续往上探直至首次超过约束；
     - 精度：`contract.accuracy.enabled = true` 时必测，否则可选（卡空余时可测）；数据集优先取契约指定，若需测但未配置则经 `MainAgent` 向用户确认，不自编；
     - prof：采集单并发（`c=1`）和贴近约束条件的多并发 prof。
   - `EXEC` 完成 `RESULT.md` 留痕并回报 `MainAgent` → `workflow` 校验并记录基线；达标则停，否则准备进入后续内环。

### 19.6 单实验目录与留痕规范（`EXEC` 遵循）

每次基线或实验必须独占一个独立目录，命名为 `exp<N>_<YYYYMMDD>_<关键参数或拓扑>`（如 `exp0_20261208_baseline`、`exp7_20261113_rate084_c8`）：

```text
exp<N>_<日期>_<关键标签>/
├── RESULT.md | REPORT.md   # 口径、指标表、结论、作废项、遗留项
├── cmd/                    # 启动脚本（如 start_p / start_d / start_proxy）与调用记录
├── aiperf/                 # 压测原始输出
├── log/                    # 服务日志（启动前必须先 mkdir -p log）
├── prof/                   # torch_npu / device prof 产物
├── hostprof/               # service_host_profiling 的 *.jsonl
├── parse/                  # 合并解析中间产物
└── result/                 # 汇总表与精度输出
```

- **启动前必 `mkdir -p log`**：避免目录不存在导致外层重定向静默失败（表现为「没日志没进程」）。
- **启动脚本继承**：基线实验（`exp0`）无前序参考实验，直接新建 `cmd/`；后续基于当前基准的新实验，**必须完整拷贝基准实验的 `cmd/` 目录到新实验目录下再针对性修改**，防止遗漏既有优化。
- **结论版本化**：被推翻的旧数字必须在 `RESULT.md` 中显式声明作废（如 `696 ms 作废`、`29.9% → 40.31% 修正`），不留模糊数字。
- **交接文档增量更新**：所有交接文档统一放 `handover/` 且文件名带时间戳，新实验补进已有交接文档对应章节，不每轮新建孤立文档。


### 19.7 模块边界的代码落地（2026-12-08 高内聚/低耦合审查后）

审查确认三个业务模块已做到零互相 import，但存在 5 处耦合/内聚问题，已全部收敛：

| 问题 | 落地方式 |
|---|---|
| `engine.py` 混入 74 行指标计算与判定 | 新增 `src/rsi/flow/judge.py`，只放纯函数：`percentile` / `metric_value` / `device_count` / `qps_per_card` / `missing_profiles` / `summarize_runs`。`engine.py` 只调用它做状态分支，已删除 `math` / `median` import（646 → 569 行） |
| `eval.perf` 输出与 `workflow` 输入字段断层，靠 LLM 转抄数字 | `run_perf` 新增 `device_count` 参数，产出固定字段的 `measured` 记录（`concurrency` / `qps_total` / `qps_per_card` / `ttft_ms` / `tpot_ms` / `ttft_source` / `tpot_source` / `extracted` / `extract_error`），同时落盘 `<exp_dir>/aiperf/c<N>/measured.json`。`workflow` 的 `output.runs` 直接透传 `results[].measured`，中间不再有 LLM 改写数字 |
| `eval` 越界创建服务侧 `cmd/`、`log/` | `ensure_experiment_layout` 只建 `aiperf / prof / hostprof / parse / result`；`cmd/` 与 `log/` 归属 `exec-agent` |
| 原子写抄 4 份、`deep_merge` 抄 2 份、回复信封构造抄 2 份 | 新增 `src/rsi/flow/common.py`：`atomic_write` / `deep_merge` / `reply_envelope` / `require_non_empty`。该模块不 import 任何业务模块，复用它不产生耦合 |
| 模块邮箱名硬编码在 engine | `eval_module` / `experience_module` 进入 `state.roles`，`create_and_start()` 与 `python -m rsi.flow start` 均可覆盖 |

**`eval` 的提取契约（不编造数字）**

`extract_measured()` 从 `metrics.json`（聚合值）与 `profile_export.jsonl`（逐请求样本）按 `eval_env.tools.perf_metrics_map` 提取；样本优先于聚合值。任一指标定位失败时 `extracted=false` 并写明 `extract_error`，`raw_metrics` 保留原样，绝不补默认值。`perf_latency_scale` 用于把提取值换算成毫秒。

**`experience` 去重索引**

`submit()` 的 `source_message_id` 幂等改为查 `<workdir>/experiences/.source_index.json`（原子写 + 独立 `.lock` 文件）；索引丢失或损坏时自动全量扫描并自我修复，另提供 `python -m rsi.flow.experience rebuild-index`。损坏的 `.md` 不再让 `list()` / `find_by_source_message()` 整体抛异常。

**`workflow` 侧的判定边界**

`judge.summarize_runs()` 对坏数据不抛异常，而是返回 `INVALID` 并给出定位到具体条目的原因（如 `BENCHMARK_INCOMPLETE:run[0]:...`），由 `engine` 决定置 `FAILED`。profile 完整性同样由 `judge.missing_profiles()` 判定。

---

## 20. 外环设计（经验治理与人评，2026-12-09 已评审定稿；一、二期已实现）

> 状态：**一期、二期已实现**（`experience` / `judge` / `engine` / `driver` / `contract` + skills 约定 + `tests/test_outer_loop.py` 20 项）；三期（流程改进类的 skills patch 落盘）未做。实现细节与偏差见 §20.9。
> 前置说明：「红藤设计」在本仓库、历史会话与资料库中均未检索到，本节按需求点名的四个指标（命中率、引用→采纳率、误用率、过期条目）自行定义。若红藤有既定公式或阈值，以红藤为准，需回改本节。评审决策见 §20.7。

### 20.1 定位与三条硬边界

外环只做**经验治理**：把内环产生的经验变成「可信、可检索、会退休」的资产。它不参与内环判定——不改基线、不改 `champion`、不决定停止条件。

职责落点（不新增模块）：

| 谁 | 管什么 |
|---|---|
| `experience` 模块 | 经验数据、结构化、指标累计、裁决落库、提升与回退 |
| `workflow` | 何时触发人评、人评窗口计时、把实验终态的采纳结果回灌经验 |
| `judge`（纯函数） | 四个指标与退休建议的计算，不做 I/O |

三条硬边界：

1. **流程改进类经验不得自动改 skills**：只能生成 skills 修改提案，人评通过才落盘；人评超时**永远不**自动应用（改的是 subAgent 的行为边界）。
2. **超时 = 项目内可用，但绝不提升（写死）**：超时后条目在项目内照常检索、照常复用，只是永远不进 hongteng 共享库（沿用 §9.2「超时不会把 pending 自动改成 accepted」）。这条不随 `review.auto_project_accept` 取值改变。
3. **引用必须显式声明**：agent 回执必须带 `cited_experiences`；未声明的实验不计入任何指标，不猜、不按时间邻近归因。

### 20.2 三类经验

| `kind` | 名称 | 谁产生 | 应用方式 | 门控 |
|---|---|---|---|---|
| `process` | 流程改进经验 | SE 或任意 agent 发现流程本身有问题 | 生成 **skills 修改提案**（改 `skills/transaction/*` 或 `skills/knowledge/*`）→ 人评 accept → 落 hongteng 仓库 | 最严：必须人评，不接受超时默认 |
| `execution` | 执行改进经验 | 基线 / 实验 / 环境准备 agent 在开发、启动、测试推理框架中反复踩的坑 | 经验条目，检索注入到 `baseline` / `init-eval-env` / `develop-experiment` / `wrap-up` | 项目内含未评，全部可检索复用；共享需 accept |
| `optimization` | 调优经验 | SE 与实验 agent 的模型调优结论 | 经验条目，SE 规划与复盘时检索 | 项目内含未评，全部可检索复用；共享需 accept |

`kind` 校验从现在的 `^[a-z][a-z0-9_-]*$` 收紧为枚举 `{process, execution, optimization}`，其他值直接拒（避免库里出现无法归类的条目）。

**项目内检索范围（三类一致，含执行类）**：`accepted`、`pending_review`、超时后的 `project_accepted` 一律在项目内可检索、可复用——**执行类也一样，不再只给 `accepted`**。只有 `rejected` 与 `retired` 不进检索。放宽后的配套要求：返回条目带 `unreviewed` 标记、未评条目排在已评之后，skill 里要求 agent 对未评条目「先验证再用，不当结论」。

### 20.3 预处理（监控与退休）

**触发**：① 每个实验进入终态后自动跑一次（只处理本轮新增 + 全部未评）；② 人类手动触发时对全量未评跑一次。

**五步**：

1. **结构化**：把自由文本补齐为经验卡字段——`conclusion`（结论）/ `reason`（原因）/ `evidence`（证据，指向 `RESULT.md`、日志、测试记录）/ `applies_when`（适用条件）/ `not_applies_when`（不适用条件）/ `source`（来源 run/exp/role）/ `owner`（责任人）/ `valid_until`（有效期）。**缺的字段标 `incomplete`，绝不编造**。
2. **去重合并**：同 `kind` + 适用条件相同 + 标题/标签相似 → 合并为一条，保留来源列表，防止库只增不减。
3. **冲突检测**：与已有 accepted 条目结论相反 → 标 `conflict`，人评必须显式裁决（保留新的 / 保留旧的 / 两条并存并写清适用条件）。
4. **指标计算**（纯函数放 `judge`，**按 `kind` 分别统计**，三类都算）：

   | 指标 | 定义 | 用途 |
   |---|---|---|
   | 命中率 | 命中条目的检索次数 ÷ 检索总次数 | 长期偏低 → 覆盖有缺口，要补条目而不是改措辞 |
   | 引用→采纳率 | 引用该条且实验被 `ADOPT` 的次数 ÷ 引用次数 | 调优类主指标；执行类作辅助（见下） |
   | 同类故障复发率 | 引用该条后，同类故障再次发生的次数 ÷ 引用次数 | **执行类主指标**：衡量「这条避坑经验是否真的挡住了坑」 |
   | 误用率 | 被**显式标记**误用的引用次数 ÷ 引用次数 | 超阈值 → 建议退休或收窄适用条件 |
   | 过期条目 | 超过 `valid_until` 未复核，或适用条件与当前契约（引擎版本 / 硬件 / 场景）不再匹配 | 进复核队列，不直接删 |

   **执行类的采纳率会被优化本身好坏污染**：一条执行经验被引用后实验仍 `REJECT`，往往是优化本身无效，而不是经验错。所以执行类以「同类故障复发率」为主指标，采纳率照算但只作辅助，不单独用来触发退休。

   **「引用后失败」单列为弱信号，不等于误用**：实验失败可能是实现问题而非经验错误；误用只认显式标记（`experience.misuse`），避免把噪声算成经验错误。

5. **退休建议**：命中高但采纳低、误用超阈值、或已过期 → 建议 `retire`，交人评确认。**退休是归档不是删除**，保留可追溯与可恢复。

**采集要求（当前完全没有，需新增）**：

- `experience.list` 每次调用记一条检索事件（查询条件 + 命中 id 列表）→ 命中率；
- agent 回执**必须**带 `cited_experiences: [experience_id]`（`wrap_up` / `plan_round` / `review_round` / `develop_experiment`）→ 引用；字段缺失**不阻塞流程**，只在 SE 复盘时提示「本轮有 N 个实验未声明引用」；
- `experience.misuse` 事件（agent 或人标记某条不适用 / 误导）→ 误用；
- workflow 在实验终态把 `compare` 判定（`ADOPT` / `REJECT`）与该实验的 `cited_experiences` 一起回灌 `experience` → 引用→采纳率；
- 执行类另需故障归类：agent 收尾时对本次踩到的坑打 `failure_tag`（可复用经验条目的 tag），用于算同类故障复发率。

### 20.4 人评

- **自动触发**：每个实验进入终态（`_finish_work`）后，workflow 发一条 `user.interaction`（`interaction_kind = "experience.review"`）给 `mainAgent`，携带「本轮新增 + 全部未评」的预处理摘要（结构化结果、冲突、指标、退休建议）。
- **手动触发**：人类随时可让主 Agent 发 `COMMAND experience.review.request`，加载**全部**未评经验（不受本轮范围限制）。
- **裁决**：`accept` / `reject` / `retire` / `edit`（改内容后 accept）。
- **窗口**：契约新增 `review` 段——`window_seconds`（人评窗口，默认 `1800`）与 `auto_project_accept`（超时是否项目内可用，默认 `true`）。超时 → 条目在项目内可检索可复用，但**写死永不提升**到 hongteng 库。
- **幂等**：按 `review_id + decision` 去重，重复提交不重复迁移。

### 20.5 两个库与状态机

- **项目经验库** `<workdir>/experiences/`：当前项目立即可用。**含未评条目**（`pending_review` 与超时后的 `project_accepted`），三类 `kind` 一律可检索、可复用；只有 `rejected` / `retired` 不进检索。
- **hongteng 经验库**：共享库，只收 `accepted`；项目固定引用其版本，不因其他项目提交而自动改变当前运行（沿用 §9.3）。位置定为 `skills/knowledge/experience-library/`，后续如需跨仓库共享再换独立 git 仓。

```text
submitted ──预处理──▶ pending_review ──accept──▶ accepted ──提升──▶ hongteng 经验库
                          │
                          ├──reject───▶ rejected   （项目经验库回退，不再检索）
                          ├──retire───▶ retired    （归档，不检索，可恢复）
                          ├──edit─────▶ pending_review（改后重走人评）
                          └──超时─────▶ project_accepted（项目内可用，不提升）
```

状态拆成两个维度，避免一个 `status` 混两件事：**项目内可见性**（`project_visible`）与 **共享状态**（`shared_status`）。项目内检索只看前者，提升只看后者。

### 20.6 接口增量（`experience` 模块）

| 消息 | 变化 | 说明 |
|---|---|---|
| `experience.submit` | 收紧 | `kind` 限三类；新增结构化字段（可缺，缺则 `incomplete`） |
| `experience.list` | 扩展 | 默认返回项目内可见的全部（含未评），条目带 `unreviewed` 标记、已评在前；记检索事件 |
| `experience.preprocess` | 新增 | 返回评审包：结构化结果、去重合并、冲突、指标、退休建议 |
| `experience.cite` | 新增 | 登记引用（`run_id` / `exp_id` / `role` / `experience_ids`）；agent 回执必须带 `cited_experiences`，缺失不阻塞 |
| `experience.misuse` | 新增 | 标记误用（`experience_id` + `reason`） |
| `experience.review` | 扩展 | 裁决从 accept/reject 扩为 accept/reject/retire/edit，并执行提升或回退 |
| `experience.review.request` | 新增 | 人类手动触发全量未评 |
| `experience.metrics` | 新增 | 返回四指标快照（按 `kind` / 条目） |

### 20.7 评审决策（2026-12-09 全部已定）

- **hongteng 经验库位置**：`skills/knowledge/experience-library/`（本仓库共享库）；后续如需跨仓库共享再换独立 git 仓，接口不变。
- **流程改进类的落盘粒度**：段落级 patch + 保留原文，便于人评对比；不做整文件替换。
- **误用只认显式标记**：误用率只统计 `experience.misuse`，「引用后失败」单列为弱信号（避免把实现问题算成经验错误）。
- **`cited_experiences` 要**：agent 回执必须声明本轮实际引用了哪些 `experience_id`（检索命中 ≠ 引用，所以必须显式）。缺失不阻塞流程，只在 SE 复盘时提示。
- **超时写死「不提升」**：超时 = 项目内可检索可复用，永不进共享库；不随 `review.auto_project_accept` 改变。
- **检索范围放宽到三类一致（含执行类）**：未评条目在项目内默认带上并复用，不再只给 `accepted`；评过的（`accepted`）才提升到 hongteng 库。配套：返回带 `unreviewed` 标记、未评排在已评之后、skill 要求「先验证再用」。
- **执行类也要看采纳率**：指标按 `kind` 分别统计，三类都算引用→采纳率；执行类另加「同类故障复发率」为主指标（采纳率对执行类会被优化本身好坏污染，只作辅助）。
- **契约新增 `review` 段**：`window_seconds`（默认 1800）+ `auto_project_accept`（默认 true）。

### 20.8 分期

- **一期**：三类 `kind` + 结构化字段 + 人评触发 / 超时 / 回退 + 两库分离（**不含指标**）。✅ 已实现
- **二期**：引用登记 + 四指标 + 退休建议。✅ 已实现
- **三期**：流程改进类的 skills patch 提案与落盘流程。⬜ 未做（`process` 类经验现在只存提案并标 `patch_pending`）

### 20.9 实现记录（2026-12-09）

**落在哪**

| 位置 | 内容 |
|---|---|
| `flow/contract.py` | `review` 段：`window_seconds`（1800）、`auto_project_accept`（true）+ 四个退休阈值 |
| `flow/judge.py` | 纯函数：`hit_rate` / `adoption_stats` / `recurrence_stats` / `misuse_stats` / `citation_declaration_stats` / `is_expired` / `condition_mismatch` / `similarity` / `duplicate_candidates` / `conflict_candidates` / `entry_metrics` / `retire_suggestion` / `experience_metrics` / `review_thresholds` |
| `flow/experience.py` | 三类 `kind`、结构化字段 + `incomplete`、五态状态机 + `project_visible` / `shared_status`、检索/引用/误用事件（append-only jsonl）、`preprocess` / `metrics` / `review`（accept/reject/retire/edit）/ `expire_reviews`、共享库提升与回退、CLI |
| `flow/engine.py` | 引用采集与回灌、实验终态触发 `experience.cite` + `experience.preprocess`、人评通知（EVENT，不需回执）、窗口超时、`experience.review` / `experience.review.request` 命令、`citation_report` 给 SE 复盘 |
| `flow/driver.py` | `review_due_run_ids`：人评窗口到期时叫醒 workflow（**包括已结束的 run**） |
| `handlers.json` | `experience.settings.experience_library = skills/knowledge/experience-library` |
| `skills/**` | 检索范围改为项目内可见（含未评，先验证再用）、各事务回执必须带 `cited_experiences`、收尾带 `failure_tags`、主 Agent 人评事件与命令 |

**与设计的偏差 / 需要知道的实现选择**

1. **阈值也进了契约 `review` 段**（`min_citations`、`misuse_retire_threshold`、`adoption_retire_threshold`、`recurrence_retire_threshold`）——设计只写了两个字段；按「门槛在契约里、不写死在技能里」的既有约定补的。
2. **冲突检测是启发式候选，不判定「相反」**：同 `kind` + 主题相似 + 结论文本不同 → 标 `conflict` 并写明 `detection: heuristic`，由人评显式裁决。不做语义判定，避免编造。
3. **条件过期只比对结构化条件**（`metadata.conditions` 的 engine / engine_version / scenario / hardware）；自由文本 `applies_when` 不解析。
4. **共享库路径未配置时 `accept` 不提升**，回执 `promotion_skipped` 明确报 `library_root_not_configured`（避免测试或误配把文件写进仓库）。提升是**写副本**，回退（reject / retire / edit）只改副本状态，**从不删除**。
5. **外环调用带 `outer` 标记**：回执照样按 `call_id` 认领，但**不阻塞**阶段推进、停止判定与后续实验；人评通知是 EVENT（不需要 COMPLETION），裁决走 workflow 的 COMMAND。
6. **同时只保留一个 open 的人评窗口**：后续实验终态的评审包会并入同一个 `review_id`（发 `experience.review.updated`），不重置 deadline。
7. **评审包落盘**：`experiences/.reviews/<review_id>.json` 存完整包，消息里只带摘要 + `detail_path`（邮箱单条上限 1 MiB）。
8. **引用声明不阻塞流程**：缺失只在 `citation_report` 里报给 SE 复盘；`experience.cite` 以 `source_message_id`（无则 `run_id:exp_id:role`）幂等。
9. **超时永不提升是写死的**：`expire_reviews` 只在项目内改状态（`project_accepted` 或仅打 `review_expired` 标记），`shared_status` 恒为 `project_only`，与 `auto_project_accept` 无关。
10. **已知边界**：driver 只在 deadline 已过时才为 review 叫醒（每轮一次，不刷状态）；`command_responses` 仍随 wake 增长（既有问题，未在本轮处理）。

---

## 21. 模块失败必须回执（2026-12-09 已实现）

**问题**：模块 handler 失败时抛 `PermanentMessageError` → `handler_worker` 走 `reject` → 消息进死信 → **请求方收不到任何回执**。而 engine 的 `pending_modules` 只在收到回执时删除，没有任何超时，于是 eval 失败一次（服务没起来 / aiperf 挂了 / 超时 / SSH 不通——真实压测里的高频事件）就让 run 永久卡在 `final` 步骤，且此时卡还处于 active，**不会释放**。实测：eval 回执不到达时连续 3 次 `workflow.wake` 均产生 0 条消息。

**语义划分**（新增 `rsi.handler.ModuleFailure`）：

| 异常 | 含义 | worker 行为 | 请求方收到 |
|---|---|---|---|
| `PermanentMessageError` | **消息本身坏了**（缺字段、类型错、未知 `message_type`），重试无意义 | `reject` → 死信 | 无 |
| `ModuleFailure` | **消息被理解，但这次执行失败了**（服务没起来、工具缺失、超时、环境未就绪） | 回 `<message_type>.failed` 事件（带原 `call_id` + `error`）并 `ack` | 失败回执 |

**engine 侧**（`_on_module_failure`）：

- 内环调用失败 → work 标 `final_status=failed`、记 `error`、转 `winding`，走与 subAgent 失败相同的收尾路径（`wrap_up` 停服务 → `resource.release` 释放卡 → `_finish_work`），**一个实验失败不会让 run 失败**；
- 基线失败 → run `FAILED`（没有基线可依赖）；
- `resource.update` 失败且无实验可归因 → run `FAILED`（没有卡池无法开始）；
- 外环（`experience.*` 或带 `outer` 标记）失败 → 只记录，**绝不阻塞内环**。

**各模块的划分**：`eval` 的 6 处执行失败（`run_final` / `perf` / `accuracy` / `prof` / `env_save` 落盘 / 记录不可用 / `eval_env` 未就绪）与 `compare` / `resource` / `experience` 的执行失败改抛 `ModuleFailure`；纯协议校验（`_require_str`、未知 `message_type`、`payload` 类型检查）保持 `PermanentMessageError`。

**测试**：`tests/test_outer_loop.py::ModuleFailureTests` 4 项——失败回执不再让 run 干等、失败实验走完收尾并归还卡、外环失败不影响 run、`_failure_envelope` 的信封形状。外环共 28 项全绿。

---

## 22. 异常分级与用户感知（2026-12-09 已实现）

**问题**：§21 让"模块失败"不再卡死，但**用户仍然感知不到**。此前的异常只有 run 级失败会经 `control.stop` 通知协调者，其余全部静默：实验级失败只写进 `work["error"]` 等 SE 复盘时间接看到；外环经验失败被 `_on_module_failure` 直接 `return []` 丢弃；死信无人看；worker 崩溃 / OOM / detached 进程消失时没有任何回执，表现为"卡住"而不是"失败"。

**原则**：异常不落盘不算处理完；落盘必须同时推给协调者；等待中的调用必须有终点。

### 22.1 三类分级（按"能否继续"划分）

| 级别 | 判定依据 | 处理 |
|---|---|---|
| `fatal` | 后续步骤**依赖其产物且无法替代** | 中止相关范围、释放资源，**等用户决定** |
| `retryable` | 失败是**瞬时的**（超时、进程崩、锁争用、连接断） | 自动重试 + 退避；耗尽后按影响升级 |
| `bypass` | 产物**可缺失或有替代**，不影响主目标 | 记录并继续，但**仍要告知用户** |

| 异常 | 级别 | 动作 |
|---|---|---|
| 基线失败 / 无卡池 / 契约无法对齐 / `state.json` 损坏 / 未知 `run_id` / 工作目录不可用 | `fatal` | `run_failed` |
| **模块调用超时**（pending 超过 deadline）/ worker 崩溃 / handler 非协议异常 | `retryable` | `retrying`（重发同一 `call_id`，新 `message_id`） |
| 重试耗尽（`attempt > max_attempts`） | 升级 | 基线/卡池 → `fatal`；实验级 → `work_failed` |
| 外环经验调用失败 / 单个非基线实验失败 / `eval` 指标未取到 / 经验文件损坏被跳过 / 人评通过但未提升 / 陌生回执 / 重复消息 | `bypass` | `ignored` / `work_failed` / `degraded` |

**升级规则**（`incident.escalate`）：同一 `source` 连续 `bypass` 达阈值（默认 3）→ 升为 `retryable`；一次成功即清零（`failure_streaks`）。

### 22.2 感知通道

```
异常源 ─┬─ 模块 handler ──→ ModuleFailure ──┐
        ├─ worker 顶层 ──→ 崩溃/死信/重试 ──┼─→ Incident
        ├─ engine 内部 ──→ 状态/协议异常 ────┤     ├─ <run>/incidents.jsonl（append-only + fsync）
        ├─ driver 巡检 ──→ 死信/坏状态 ──────┤     ├─ state["incidents"]（最近 200 条）
        └─ 模块降级 ─────→ warnings ────────┘     └─ EVENT workflow.incident → coordinator
```

`workflow.incident` 的 payload：`severity / source / action / error / error_type / impact / next / run_id / exp_id / stage / step / message_type / call_id / attempt / max_attempts / detail`。`impact` 说影响，`next` 说"要不要人做点什么"。

协调者（`main-coordination` 技能 §5c）**必须向用户复述**级别、影响、下一步：`fatal` 停下来问用户；`retryable` 告知正在重试、不干预；`bypass` 告知什么被跳过、无需操作。用户确认后发 `COMMAND incident.ack`（`incident_ids` 或 `all`），不再重复提示。

### 22.3 为此新增的机制

1. **engine 侧模块调用 deadline**：`pending_modules` 增加 `sent_at` / `deadline` / `attempts`，`_advance` 检查超时。超时 → 重发同一 `call_id`（迟到回执仍能匹配）的新消息（邮箱按 `message_id` 去重，所以必须换 id）；耗尽 → 按 `_on_module_failure` 的真实影响处理。deadline 与 `max_attempts` 取自 `handlers.json` 的 `timeout` / `max_attempts`。
2. **worker 崩溃兜底**：`handler_worker.main` 顶层捕获所有异常（含 entrypoint import 失败、注册缺失），写 `<mailbox_root>/incidents.jsonl` 并以非零码退出。
3. **死信必须回执**：消息进死信前先给请求方发 `<message_type>.failed`，否则请求方永久等待。`_answer_failure` 覆盖 `max_attempts` 超限、`PermanentMessageError`、handler 主动 `reject` 三条路径。
4. **driver 巡检**：`forward_worker_incidents`（转发 worker 日志，按行游标去重）、`report_broken_runs`（state 不可读的 run 此前对 driver 永久隐形）、`report_dead_letters`（按 key 去重）。driver 自身异常也写 incident。2026-12-10 起还替"有信没人处理"的模块邮箱重拉 worker（`restart_dead_workers`，§25.1）。
5. **模块降级上报**：`experience` 的损坏文件与 `promotion_skipped`、`eval` 的 `problems` / 未取到指标 / 精度无分数，在回执里带 `warnings`，engine 转成 `degraded` 事件。
6. **engine 自身异常**：`flow/handler.handle` 捕获 `ProtocolError`（→ `reject` + 事件）与其它异常（→ `retry` + 事件），不再直接进死信。
7. **CLI**：`python -m rsi.flow status` 末尾输出未处理 incident 摘要；新增 `python -m rsi.flow incidents --run-id X [--all] [--severity ...]`。

### 22.4 边界

- 重试是**幂等假设**下的重发：模块侧按 `call_id` 自行去重；若某模块重发会重复执行，需要它自己识别同一 `call_id`。
- worker 崩溃到 driver 下一次巡检之间仍有窗口；engine 侧 deadline 是兜底，不依赖 driver 存活。（worker 被
  硬杀后由 driver 重拉，见 §25.1；等锁等满期限的 worker 只是退出，不算崩溃。）
- `bypass` 的即时推送会产生噪音（尤其 `eval` 指标缺失），但异常本就该让人看到；需要时用 `incident.ack` 收敛。
- driver 的死信巡检按 `(role, message_id)` 去重，游标文件丢失时会重新报告一轮。

**测试**：`tests/test_incident.py` 25 项——记录与升级规则、engine 三类分级、超时重试与耗尽、迟到回执仍能匹配、外环失败不再被丢弃、连续失败升级、`incident.ack`、worker 崩溃/死信回执、driver 三种巡检、engine 协议异常上报。其余 78 项无回归；`tests/test_flow.py` 的 5 项失败为改动前既有的旧串行模型漂移（`state["pending_action"]` 单数键），与本轮无关。

---

## 23. 步骤输入输出的结构化定义（StepSpec，2026-12-09 设计稿）

**问题**：每一步"谁做、给什么、交什么"目前散在四处且互不校验——engine 构造任务时的 `inputs` dict（`_enter_stage` / `_issue_work_task` / `_send_module`）、收结果时的手写 `if / raise`（`_complete_*` / `_on_module_reply`）、`skills/transaction/*/SKILL.md` 的字段表、`skills/knowledge/module-interfaces/SKILL.md` 的模块表。`output_type` 只是一个名字字符串，全仓没有任何 schema 与它绑定；模块回执在 `_on_module_reply` 里直接 `payload.get(...)`，缺字段静默变 `None`（`eval.prof` 缺 `prof_dir` 不报错、`resource.apply` 的 `allocation` 缺 `alloc_id` 要到释放卡那步才炸）；`wrap_up` 的输出除 `exp_id` 外完全不校验。约束不生效，过程就不可控。

**原则**：输入输出定义是**流程结构**，属于 engine，由 Python 固定实现拥有并修改；使用点（agent、模块、人）都能拿到同一份定义；不合规要有可行动的回执，而不是把流程卡死。

### 23.1 归属与修改

| 东西 | 谁拥有 | 怎么改 |
|---|---|---|
| **StepSpec**（每步的输入输出结构） | engine（`src/rsi/flow/steps.py`） | 改代码，走 Git |
| contract（ISL / OSL / APC、卡数、阈值、人评窗口） | 人确认 | 对齐阶段写入 `contract.yaml` |
| skills（怎么分析、怎么做） | agent 知识 | 提案 → 人评审 |

- 定义是**代码级**的：新增或修改某一步的输入输出，只能改 `steps.py`。运行时**没有任何写入路径**——不设"注册步骤"的命令，不接受 agent 或主 Agent 提交 spec，state 里不存可写副本。
- run state 只记 `spec_version`（全部 spec 规范化 JSON 的 sha256 前 12 位），用来回答"这次 run 用的是哪一版定义"。
- skills **不再描述"交哪些字段"**，只写"你的输入输出定义在任务 payload 的 `io_spec` 里，按它回报"。

### 23.2 StepSpec 结构

```python
StepSpec(
    step_id="se.plan_round",          # 唯一标识
    kind="agent_task",                # agent_task | module_call | outer_call | command | human_input
    message_type="subagent.task",
    operation="plan_round",
    role_key="optimizer",             # 从 state["roles"] 取，绝不硬编码角色名
    inputs=[Field("round", "int", required=True, source="state.round"), ...],
    outputs=[
        Field("analysis_report", "path", required=True),
        Field("experiment_cards", "list[experiment_card]", required=True, min_items="experiments_per_round"),
        Field("code_repo", "dict", required=False),
        Field("cited_experiences", "list[str]", required=True, allow_empty=True),
    ],
    writes={"analysis_report": "state.analysis_report", "code_repo": "state.code_repo?"},
    deadline_seconds=1800, max_attempts=3,
)
```

类型系统只做够用的：`str / int / bool / path / list[T] / dict / enum / ref(ArtifactRef)`，约束 `required / min_items / enum / nullable / allow_empty`。**嵌套结构也要声明**，并且**声明了就要往里查**：单值记录字段（如复盘的 `merge_experiment`）曾经只判"是不是对象"，里面的字段一个都没校验；`io_spec` 的骨架也曾把记录给成 `{}`，agent 照抄空对象就能过。§29 修掉了这两处（递归校验 + 骨架展开 + `records` 字段表随任务下发）。

`writes` 只覆盖**纯字段落盘**（输出字段 → state 或 work 的哪个键，`?` 表示存在才写）；流程分支（达标停机、`max_cycles`、合并实验调度）仍留在 engine，不进 spec。

### 23.3 三条获取路径（使用点都能拿到）

| 使用点 | 怎么拿到 |
|---|---|
| subAgent | `subagent.task` 的 payload 带 `io_spec`（该步 inputs / outputs 字段表 + 回报骨架），随任务下发；agent 不需要去别处查 |
| 模块 handler（eval / resource / compare / experience） | 同在 flow 包内，直接 `from .steps import REGISTRY` 校验入参与回执 |
| 人 / 主 Agent | `python -m rsi.flow steps [--step X] --format md\|json` **只读**导出 |

- `steps.py` 是纯声明 + 校验函数，只 import 标准库、`..messages`（`ArtifactRef`）与 `.common`，**不 import 任何业务模块**——与 `judge.py` / `common.py` 同级，不破坏"三业务模块零互相 import"。
- `io_spec` 是几十个字段的小 JSON，远低于邮箱单条 1 MiB 上限；大对象（压测样本、prof）仍走 `ArtifactRef`。
- engine 自己的构造与校验也从同一个 `REGISTRY` 取，engine 内部不再保留第二份手写字段表。

### 23.4 在途一致性

定义改了不能让已下发的任务突然不合规：`pending_actions[task_id]` 存 **io_spec 快照 + 指纹**，completion 用**快照**校验；`spec_version` 记在 state 里供审计。这样"使用点拿到定义"在时间维度上也成立——任务拿到的是它被下发那一刻的定义。

### 23.5 失败语义（唯一的行为改变）

现状：输出不合规 → `ProtocolError` → `flow/handler.handle` 判 `reject` → 消息进死信 + `workflow.incident`（bypass）；agent 只知道"这条消息无法处理"，不知道缺哪个字段；而 `pending_actions` 那一步**没有 deadline**（只有模块调用有 `_check_module_timeouts`），会永久挂着。

改为：

1. 输出校验失败**不 reject**：engine 自己捕获，发 `EVENT subagent.task.failed` 给 coordinator（Completion 的默认回复对象），payload 为 `operation / task_id / violations[{field, rule, message}] / attempt / max_attempts / io_spec`；`disposition="ack"`，**pending action 保留**，`state_version` 不变。
2. agent 修正后用**同一 task_id** 重传（新 `message_id`）；`message_responses` 记录失败那次的出站，重放同一条坏消息得到同样的失败回执，不重复迁移。
3. 超过 `max_attempts`（默认 3）才升级为 incident：串行阶段 → `fatal`，实验级 → `work_failed`（沿用 §22 的分级）。
4. **agent 任务也加 deadline**：`pending_actions` 增加 `sent_at / deadline / attempts`，超时重发同一 `task_id` 的任务（新 `message_id`）并计 attempt，耗尽按第 3 条升级。
5. 顺带拆掉一个隐式依赖：`_handle_completion` 现在在输出校验**之前**就 `pending_actions.pop(task_id)`（`engine.py:451`），只靠"抛异常时 `handle` 不 save"才没丢任务；改成显式保留后这条依赖消失。

这与 §21"消息进死信前必须先给请求方发回执"一致——subAgent 这条路径此前没有做到。

### 23.6 步骤 IO 清单（28 个）

**A. subAgent 事务（9 个，`subagent.task`；现由 `_enter_stage` / `_issue_work_task` 构造）**

| step_id | 输入（必填） | 输出（必填） | 落键 / 后续 |
|---|---|---|---|
| `se.align_contract` | workdir、workspace_mode、existing_files、existing_contract、existing_contract_error、contract_template | `contract`（经 `validate_contract`） | `state.contract`、`contract_path`（写 `contract.yaml`）→ EVAL_INIT |
| `eval_init.init_eval_env` | workdir、contract、eval_mailbox、experience_mailbox、citation | `ready=true`、`eval_env_file` | `state.eval_env_ready`、`eval_env_file` → BASELINE |
| `code.pull_code` | workdir、contract、framework、target_dir | `code_repo.path` | `state.code_repo` → SE_PLAN |
| `se.plan_round` | round、workdir、contract、baseline、current_main、code_repo、pool、previous_analysis_report、history、experiments_per_round、output_dir、resource_mailbox、experience_mailbox、citation | `analysis_report`、`signature`、`diagnosis`、`profile_refs`、`experiment_cards`（恰好 N 张）、`cited_experiences` | `state.analysis_report`、`state.diagnoses[id]`、`code_repo?`；调度一批 cards + `experience.cite` |
| `se.review_round` | round、workdir、contract、code_repo、current_main、pool、batch、results、history、previous_analysis_report、experiments_per_round、output_dir、experience_mailbox、citation、citation_report | `cited_experiences`；按分支要 `next_cards`（恰好 N 张，且必须同带 `signature` / `diagnosis` / `profile_refs`）或 `merge_experiment` | `state.last_review`、`state.diagnoses[id]?`、`analysis_report?`、`code_repo?`；达标停机 / 合并 / `max_cycles` / 下一轮 |
| `exp.prepare_experiment` | workdir、exp_id、kind、title、card、baseline、code_repo、suggested_exp_dir、allocation | `exp_dir`；可选 `branch`、`worktree`、`notes` | `work.exp_dir`、`branch`、`worktree`、`prepare_notes` → prepared |
| `exp.baseline` | workdir、exp_id、kind、contract、exp_dir、allocation、eval_mailbox、experience_mailbox | `endpoint`、`concurrencies`（非空 list[int]）；可选 `accuracy`、`accuracy_datasets` | `work.endpoint`、`concurrencies`、`accuracy` → ready |
| `exp.develop_experiment` | workdir、exp_id、kind、contract、round、title、card、baseline、code_repo、exp_dir、branch、worktree、allocation、eval_mailbox、experience_mailbox | `endpoint`；可选 `extra_concurrencies`、`notes` | `work.endpoint`、`extra_concurrencies`、`develop_notes` → ready |
| `exp.wrap_up` | workdir、exp_id、kind、title、exp_dir、endpoint、branch、worktree、allocation、final_record、compare、profiles、aborted、abort_reason、error、experience_mailbox | `exp_id`（须与 work 一致）；**建议新增必填** `result_md`、`service_stopped` | `work.result`、`wrapped` → wrapped（→ 释放卡） |

`wrap_up` 是现状校验最弱的一步：除 `exp_id` 外不校验，"服务没停掉"目前无人发现。

**B. engine → 模块（7 个，COMMAND 带 `call_id`，回执 EVENT）**

| step_id | 请求 | 回执（engine 读取的字段） | 落键 / 后续 |
|---|---|---|---|
| `resource.update` | workdir、machines、ports? | machines、capacity、revoked、denied_requests | `state.pool`；revoked → 中止实验，denied → 实验 failed |
| `resource.apply` | workdir、requester、exp_id、purpose、cards、wait | status（granted / queued / denied）、allocation、request_id、position、reason | `work.allocation`、`request_id`、`queue_position` |
| `resource.query` | workdir、request_id | 同 `apply`；status=revoked → cancelled | 同上 |
| `resource.release` | workdir + alloc_id（释放）或 request_id（取消排队） | released、cancelled_requests | `allocation.state=released` → 收尾 |
| `eval.final` | workdir、exp_id、endpoint、exp_dir、device_count；基线带 concurrencies / isl / osl / apc / dataset / accuracy_datasets，非基线带 sweep_from + concurrencies | 记录视图（各并发点 qps_per_card、ttft / tpot 分位数、complete、problems、record_file、scenario、concurrencies、warnings） | `work.final_record`（原样透传）、基线 `target_reached` |
| `eval.prof` | workdir、endpoint、exp_dir、concurrency、isl、osl、apc、label | concurrency、prof_dir、hostprof_dir、parse_dir | `work.profiles[label]` |
| `compare.run` | workdir、exp_id、baseline_exp_id、candidate、baseline、policy | verdict、decision、reasons、notes、candidate、baseline、threshold_qps_per_card、accuracy、target_reached、result_file | `work.compare`、`verdict`、`decision`；merge + ADOPT → `state.main_exp` |

**C. 外环 experience（4 个，`outer=True`，回执不阻塞内环）**

| step_id | 请求 | 回执 | 后续 |
|---|---|---|---|
| `experience.cite` | workdir、run_id、exp_id、role、round、experience_ids、declared、decision、failure_tags（实验级另带 kind、status） | event_id、declared、duplicate | 无 |
| `experience.preprocess` | workdir、scope（experiment / all）、contract、trigger | review_id、summary、entry_ids、retire_suggestions、duplicates、conflicts、metrics、library、detail_path | `entry_ids` 非空 → 开或更新人评 → `EVENT experience.review.requested / .updated` |
| `experience.review` | workdir、experience_ids、decision、reviewer、review_id、patch、note | updated、promoted、withdrawn、promotion_skipped | 无（`promotion_skipped` → warnings） |
| `experience.review.timeout` | workdir、review_id、experience_ids、auto_project_accept | expired | `EVENT experience.review.timed_out` |

**D. 人 / 主 Agent → workflow（8 个；COMMAND 需 `extensions.idempotency_key`）**

| step_id | payload | 校验现状 | 后续 |
|---|---|---|---|
| `run.stop` | reason | 无 | `status=STOPPING`、`stop_reason` |
| `experiments.abort` | exp_ids（非空 list）、reason | 有 | `work.final_status=cancelled` |
| `resource.changed` | machines（非空 list）、ports? | 有 | 转 `resource.update` |
| `workflow.wake` | 无 | 无 | driver 的 tick，只跑正常推进 |
| `incident.ack` | incident_ids（非空 list）或 all=true | 有 | 记入 `incident_acks` |
| `experience.review.request` | 无（需已有 workdir） | 有 | 转 `experience.preprocess(scope=all)` |
| `experience.review` | experience_ids（非空）、decision（accept / reject / retire / edit）、reviewer?、review_id?、patch?、note? | 有 | 转 `experience.review`，并把该 review 标为 resolved |
| `workspace.select`（`user.interaction`） | questions[mode、workdir] → 回报 answers{workdir、mode、existing_files、existing_contract} | 有 | `state.workdir`、`workspace_mode`、`workspace_scan` → ALIGN_CONTRACT |

**E. workflow → coordinator 的事件（不需 completion）**：`workflow.incident`（§22.2）、`experience.review.requested / .updated / .timed_out`，以及本节新增的 `subagent.task.failed`。

### 23.7 分期

1. **一期（约束生效）**：`steps.py` + 28 个步骤的 request / response spec；输出校验 + 结构化失败回执 + agent 任务 deadline；**默认 shadow 模式**（只记 incident 不拒绝），先看 agent 实际回报缺什么。
2. **二期（消除手写）**：inputs 构造改为 spec 驱动；模块侧（eval / resource / compare / experience）入参与回执校验统一走 `REGISTRY`，替换手写 `require_non_empty`；`_complete_*` 的落键改 `spec.apply`。
3. **三期（可查询）**：`python -m rsi.flow steps` 只读导出；skills 字段表删除，改为指向 `payload.io_spec`；加测试断言 skills 不再残留字段表。

### 23.8 边界与风险

- 严格校验会暴露**已经不合规**的回报（尤其 `wrap_up`），直接 enforce 可能短期大量 failed → 必须 shadow 先行。
- 最大的失败模式是 spec 变成"第四份要同步的文档"：必须坚持构造、校验、导出三处都从 `REGISTRY` 生成，否则又回到多处真源。
- agent 任务超时重发依赖 agent 侧按 `task_id` 幂等（不重复起服务、不重复申请卡）；skills 需明确这条。
- `writes` 只声明字段落盘，不得吞掉 `_complete_plan_round` / `_complete_review_round` 里的流程分支。
- `io_spec` 是 payload 的新增键，与 `messages.py` 的 `_valid_subagent_action`（只要求 role / objective / inputs / output_type 且 inputs 为对象）兼容，不动协议层。

### 23.9 默认取值（评审未逐项确认，按推荐执行，可改）

1. **失败语义**：采纳 §23.5——结构化 `subagent.task.failed` 回执 + 保留 pending action 允许重传，默认 3 次后升级 incident。
2. **一期 shadow**：默认开 shadow（只记 incident 不拒绝），二期切 enforce。
3. **skills 字段表**：随任务下发 `io_spec` 后，9 个事务 SKILL.md 的 inputs / 回报字段表删除，只留一句指向 `payload.io_spec`——否则又成第二份真源。

### 23.10 实现记录（2026-12-09，用户要求「开始改，所有流程都要定义清晰的输入输出」）

**落地**：`src/rsi/flow/steps.py`（新增，纯声明 + 校验，零业务 import）+ engine / handler / handlers.json / skills / tests 改动。

- **`steps.py`**：`Field` / `StepSpec` / `Violation` / `REGISTRY`（28 步：agent_task 9、module_call 7、outer_call 4、command 7、human_input 1）；命名记录类型 `RECORDS`（`experiment_card` / `final_record` / `allocation`）；`check_fields` 做 required / type / enum / non_empty / nullable / 嵌套记录逐项校验；条件规则用 step 级 `check_output` / `check_request` / `check_reply`（卡片数量、`review_round` 是否必须给下一轮卡、`exp_id` 一致性、`resource.release` 二选一、`granted` 必须带 `alloc_id`…）；`io_spec()` / `io_spec_hash()` / `spec_version()` / `export()` / `render_markdown()` / `spec_from_dict()`。
- **engine**：
  - `_issue` 给每个 `subagent.task` / `user.interaction` 的 payload 加 `io_spec`，并把 **spec 快照 + 指纹 + deadline + attempts** 记进 `state["pending_specs"]`；发出前自检 inputs，不合规记 incident（engine 侧问题）但仍下发。
  - `_handle_completion` 改为**先按快照校验、合格才 pop pending action**；不合格发 `EVENT subagent.task.failed`（`step_id / operation / task_id / violations / attempt / max_attempts / io_spec`），pending action 与 `state_version` 保持不变，同 `task_id` 可重传；耗尽 3 次按真实影响升级（串行阶段与基线 → `fatal` + run FAILED，实验级 → `work_failed` + winding）。
  - 新增 `_check_agent_timeouts`：agent 任务也有 deadline（此前只有模块调用有）。
  - `_send_module` 自检请求、_on_module_reply 校验回执：不合规只记 incident（`degraded` 语义），**不阻塞**——回执已经到，流程必须能走完。
  - `handle()` 对 COMMAND 先按 spec 校验，不合规 `ProtocolError`（保持 reject 语义）。
  - state 新增 `spec_version` / `pending_specs` / `pending_events`（构造消息时产生的事件，handle 末尾统一发出）。
  - `_wind_down`：`work["agent_timeout"]` 时不再派 `wrap_up`（agent 已失联），直接归还卡并发 incident 说明服务可能仍在运行。
- **handler / CLI**：`FlowEngine(step_spec_mode=...)` 来自 `handlers.json` 的 `workflow.settings.step_spec_mode`（`enforce` / `shadow`）；新增只读子命令 `python -m rsi.flow steps [--step X] [--format md|json]`（不需要 `--workdir`）。
- **skills**：9 个事务技能在「触发」后插入统一约定（`io_spec` 为准、字段表不在技能里维护、`subagent.task.failed` 的处理）；`main-coordination` 转交任务时一并给 `io_spec`，并新增事件 **5d `subagent.task.failed`**。

**与 §23.5 / §23.9 的偏差（有意为之）**：

1. **默认 `enforce` 而不是 shadow**：用户明确要求「所有流程都要定义清晰的输入输出」，约束必须真的生效；`shadow` 仍可用（改 `handlers.json` 一行）。shadow 下违规仍会**落盘 incident**（`_incident` 立即写 `incidents.jsonl`），不会因为后续 `ProtocolError` 丢失。
2. **agent 任务超时不重发**（`resend_on_timeout = False`）：重发一个会改现场的任务可能起第二个服务、重复建目录。超时直接按真实影响升级——串行阶段与基线 → run FAILED；实验级 → work failed、走收尾归还卡，并发 incident 说明被测服务可能仍在运行。重发能力保留在代码里，只对显式声明幂等的步骤开启。
3. **`user.interaction`（`workspace.select`）的答案不合规仍 reject**：那是主 Agent 报的工作目录事实，不是可以「补齐重传」的任务输出，engine 自己的硬校验也保留。
4. **模块请求 / 回执不合规只记 incident 不阻塞**：请求是 engine 自己构造的（engine 侧 bug，报出来即可）；回执已经到达，阻塞会变成新的挂起。
5. **契约收紧**：四个实验步骤（prepare / baseline / develop / wrap_up）的输出新增必填 `exp_id`；`wrap_up` 新增必填 `result_md` 与 `service_stopped`（此前除 `exp_id` 外完全不校验，「服务没停掉」无人发现）。已有测试按新契约补齐。

**测试**：`tests/test_steps.py` 29 项（注册表完整性、字段与嵌套记录校验、条件规则、快照往返、只读导出、engine 的 io_spec 下发 / 结构化退回 / 同 task_id 重传 / 次数耗尽 / shadow / 命令拒绝 / agent 超时 / 模块回执有洞不阻塞 / 运行时无写入路径）。全量 174 项，仅剩 `tests/test_flow.py::FlowEngineTests` 那 5 项既有旧串行模型漂移（`state["pending_action"]` 单数键），与本轮无关。

**未做（三期剩余）**：skills 里原有的 inputs / 回报字段表尚未删除（已加「以 `io_spec` 为准」的约定）；`_complete_*` 的落键仍是手写，未改成 `spec.apply`；模块侧（eval / resource / compare / experience）自身的入参校验仍是手写 `require_non_empty`，未统一走 `REGISTRY`。

## 24. workflow 状态机（2026-12-09 重新设计并实现）

取代 §23.10 里描述的旧 engine 实现（2637 行的 `FlowEngine` + 只包了实验步骤的 `states.py`）。线上协议
（`message_type`、payload、回执格式）、`stage` 名、实验 `step` 名都没变，只新增实验步骤 `probe`。

### 24.1 模型

前四条是你定的；第 5 条是第 4 条的延伸（回执类型不从请求名推，是接真模块时实测得出的）。

1. **每个状态一个类**。run 的每个阶段一个类（`phases.py`），实验的每个步骤一个类（`experiment.py`）。
2. **状态 = 正在等的那条消息**。进入状态时发出它要等的请求（`enter`），回执来了决定去哪
   （`on_reply` 返回下一个状态名）。发消息只发生在进入状态的时候。
3. **每个状态都能收到任何一种消息**；没有为某种消息写 `on_<消息>` 的状态，收到就是 `IllegalMessage`
   ——这是代码 bug，直接报错，不吞、不绕、不记一条事故继续跑。走到没声明的出边是 `IllegalTransition`。
4. **每条消息有自己的定义文件**（`schemas/messages/<id>.json`，见 `steps.py` 文件头）。workflow 发出的
   消息必须与定义完全一致（字段不多不少、类型对、条件规则满足），否则什么都不发。
5. **回执的类型写在定义里**（`reply_type`），不从请求的名字推：`eval.final` / `eval.prof` 的回执是
   `eval.result`，`experience.cite` 的回执是 `experience.cited`；失败回执是 `<请求>.failed`。

### 24.2 文件与职责

| 文件 | 只管 |
|---|---|
| `machine.py` | `State`（一个状态）、`Machine`（一份落盘记录 + 状态类表，只有 `goto` 会换状态，离开状态时取消它留下的等待）、投给状态的七种消息、启动期自检 |
| `waits.py` | 在途等待登记簿 `state["waits"][id]`：谁在等、等到什么时候、回执谁接；放弃一条等待（agent 任务先发 `control.cancel`） |
| `phases.py` | run 的 8 个阶段 + 收场 `STOPPING`；基线结束、整轮结束时 run 去哪；资源池的初始化与变更；一批实验卡的登记 |
| `experiment.py` | 实验的 12 个步骤；一步失败 / 被取消 / 被中止 / 超时怎么收尾 |
| `engine.py` | 壳：`Ctx.send`（发消息的唯一出口，按定义严格构造并登记等待）、进来的三种消息、一步失败算谁失败的唯一判定、期限扫描、落盘与幂等重放 |
| `spec_check.py` | 回执按"下发那一刻的定义快照"校验；不合规退回重传，次数用完判失败 |
| `reporting.py` | 事故落盘与推送；每一类失败事故的说法（哪一级、影响什么、下一步） |
| `commands.py` | 7 条 COMMAND → 动作 |
| `outer_loop.py` | 经验治理、人评窗口（不阻塞内环） |
| `steps.py` | 定义文件的加载与校验 |

### 24.3 两张图

**run**（`state["stage"]`，名字不变）：`SELECT_WORKDIR → ALIGN_CONTRACT → EVAL_INIT → BASELINE →
PULL_CODE → SE_PLAN → EXPERIMENTS → SE_REVIEW → EXPERIMENTS …`。任何阶段都可能被叫停、或因这一步
失败而结束：都是去 `STOPPING`（`RunMachine.common_targets`），收场完落到 `STOPPED` 或 `FAILED`。
`status` 不单独维护，由阶段名推出（不是收场与终点时都是 `ACTIVE`）。

**实验**（`state["experiments"][exp_id]["step"]`）：`applying → (queued ⇄ polling)* → prepare →
probe | develop → final → compare → prof_single → prof_multi → wrap_up → release → done`。基线走
`probe`（探并发），其余走 `develop`；基线不经过 `compare`。失败 / 被取消 / 被中止 / 超时这四种消息每个
步骤都接受：服务已经起来的先让 subAgent 收尾（`wrap_up`）再还卡，没起来的直接还卡（`release`）。

### 24.4 一次处理

```
收到消息 → 在 waits 里找等它的那一个（task_id / call_id）
        → 交给它的 owner（run 的当前阶段，或某个实验的当前步骤）
        → owner 换状态（此时才发消息）→ 推进（期限、人评窗口、收场、排队的实验）→ 落盘 → 发出
```

一次处理是一个整体：中途报错就不落盘，这次要发的消息也一并作废。

**回执必须有人接**：挂在状态上的等待由那个状态接；不挂在状态上的 run 级调用由发出时指定的 `on_reply`
接（卡池更新、评审包）；只有外环里"只是告知对方"的调用（登记引用、人评裁决、人评超时）可以谁都不接
——回执按定义核对后就算完，绝不投给"当前阶段"。别的 run 级调用不指明 `on_reply` 在发出前就被拒绝。

**收场**：人叫停、达标、轮数用完、失败都先进 `STOPPING`：放弃 run 名下的等待，在途的实验逐个中止；
在途实验都收完、没有还在等回音的，才落终点并发 `control.stop`（所以收尾任务不会被 `control.stop`
关掉）。谁先下结论谁的算数。基线失败是当场宣告的（`STOPPING`，结论 `FAILED`），基线自己的收尾在
收场里做完——否则失败与人叫停之间会有一个"人停盖掉失败"的窗口。

### 24.5 行为变化（相对 §23.10）

1. 修掉三处回归：收尾中 stop / abort 不再重派 `wrap_up`；被中止后迟到的模块回执、被取消任务迟到的
   回执不再变成事故（记在等待的 `late_replies` 里）。
2. **只有 enforce**：shadow 模式取消（`handlers.json` 里写 shadow 按 enforce 处理）。
3. **发不出去就不发**：workflow 自己构造的消息不合规原来只记事故、照发；现在报错、什么都不发。
4. **模块回执不合规 → 这一步失败**：原来只记事故、带着洞继续。
5. **没人等的回执 → 报错进死信**：原来记一条 `ignored` 事故。
6. 基线失败：见 24.4。
7. 卡池更新在途时又来变更：记下、回执后补发（原来丢后一条）。
8. `resource.release` 失败后实验照样结束（原来永远卡在 `release`）。
9. `experiments.abort` 的 `exp_id` 不存在 → 报错（原来静默忽略）。
10. 实验的 agent 任务失败也记 `work_failed`（原来只有模块失败才记）。
11. `state.json` 内部结构：`waits` 取代 `pending_actions` / `pending_specs` / `pending_modules` /
    `cancels_sent`；去掉 `wrapped` / `release_sent` / `release_kind` / `agent_timeout` /
    `resource_pool_ready` / `pool_update_in_flight` / `stop_notified`。在途 run 需重开。
12. 给 SE 的 `results[*]` 不再带内部标志字段。
13. run 名下的 agent 任务在收场时不再等取消的确认（`control.stop` 本来就会让协调者关闭全部实例）。
14. driver：`STOPPING` 的 run 也会被叫醒（原来只叫醒 `ACTIVE` 的，收场期间的回执没人处理）。
15. `compare.run` 的回执在判定为 `BLOCKED` 时 `candidate` / `baseline` 是 null：定义改成允许为空。
    （§23 的旧表写的也是非空，但旧引擎不校验模块回执，所以一直没暴露。）
16. 期限到点就判：driver 发现有等待过了期限就叫醒 workflow（见 §25）。原来期限只在"正好有别的消息
    进来"时才被检查，晚到的回执常常被放过。
17. 模块调用的期限从"轮到它"算起（见 §25.1）：一个邮箱一次只处理一条消息，发出时按它前面还有几条调用
    给时间，前面的回了再提前。原来一律从发出时算起，并行时排在后面的调用还没开始就会被判超时。
    （`parallel` 的邮箱一条消息一个进程、到了就开始，没有排位，期限从发出算，见 §27。）

### 24.6 已知未做

- 实验在 `applying` 时被中止，之后迟到的 `granted` 会被丢弃，卡可能挂在资源模块里。
- subAgent 发给模块的消息（如 `eval.env_save`）不是 workflow 发的，没有定义文件。
- 卡申请被拒（`denied`）、排队中被卡池变更拒排：实验按失败收尾，SE 在本轮结果里看得到，但不记事故，
  用户不会被主动告知（旧引擎也是如此；要不要报、报成哪一级，待定）。
- eval 一条消息一个进程（§27）；排位只对串行邮箱有意义，且只算本 run 发往同一邮箱的调用。
- driver 重拉 worker 的记忆（冷却、次数）只在 driver 进程里，driver 重启后重新计数。

**测试**：
- `tests/test_flow_machine.py`（37 项，走真实的 `FlowEngine.handle`，回执是手写的）：两张图自检、每个
  状态发的就是它等的、全流程到达标、排队轮询、中止 / 停止时的收尾与迟到回执、单个实验失败、基线失败、
  不合规的回执与请求、没人接的回执不打扰当前阶段、卡池变更在途、期限、外环不阻塞、driver（收场中也叫醒、
  过期就叫醒、给死掉 worker 的邮箱重拉）、模块调用排队的期限。
- `tests/test_flow_modules.py`（6 个场景）：workflow 发给 eval / resource / compare / experience 的每条调用
  由模块真实的 handler 在进程内执行（eval 用 dry_run），回执原样喂回。它专门抓"定义与模块实际回执
  不一致"和"卡漏还"：整轮、排队后被释放的卡唤醒并获批、拒批、卡池变更的回收与拒排、排队中停止
  （撤回申请）、人评窗口的开 / 裁决 / 超时；每个场景结尾用 resource 模块自己的账本核对没有卡还在占用、
  队列为空。上面第 5 条与 24.4 的"回执必须有人接"就是它抓出来的。

---

## 25. 模块挂了不能拖垮 run（2026-12-09 修复，2026-12-10 补完）

**现象**（一次演练里遇到的）：eval 的 worker 在基线采 prof 时死了。eval 配的是 `max_attempts=1`，那条
`eval.prof` 留在 eval 邮箱的队列头，尝试计数已经是 1，而且没有任何回执。之后谁再往 eval 邮箱发一条消息，
被唤醒的 worker 都会先撞上它、回一句 `exceeded max_attempts=1`（真实错误已经丢了）；如果之后再没有消息进
这个邮箱，就没人知道这件事。这条失败回执还会被记成 FATAL，哪怕它只是一个实验的调用。

**原因**：`handler_worker` 在 handler 抛异常（或要求重试）时一律把消息留在队列里然后退出，不管这次是不是
最后一次允许的尝试。

**改了四处**：

| 哪里 | 改了什么 |
|---|---|
| msg 核心 `handler_worker.py` | handler 失败，而这次已是最后一次允许的尝试：**当场**回失败回执并进死信，不把消息留在队列里等下次唤醒。回执带真实原因（`exceeded max_attempts=1: RuntimeError: …`）。还有次数的行为不变：消息留在原地，下次这个邮箱收到消息时重试。 |
| msg 核心 `handler_worker.py` | 次数用尽不再一律记 FATAL。带 `call_id` 的请求（workflow 发出的调用）只要回执送到了，严重级别由 workflow 判定，worker 只记 BYPASS；回执送不出去、或者消息本身不是调用（比如模块给 workflow 的回复），才记 FATAL。 |
| workflow `driver.py` | 多一种叫醒：run 里有等待过了期限，就发 `workflow.wake`（`reason=deadline`），让 workflow 自己到期判定（重发、判失败、收场）。 |
| workflow `engine.py` | 到期扫描是按快照遍历的：轮到某条等待时如果它已经不等了（前一条的判定把 run 送进了收场，把它取消了），跳过。原来会在这里崩（`KeyError: 'sent'`）。 |

**现在的行为**：

- handler 抛异常或要求重试，且次数用尽：worker 自己当场回执，与后面有没有消息无关。影响多大仍由失败的
  是哪一步决定（规则没变）：`eval.final`、`compare` 这类失败让实验失败——普通实验只失败它自己（收尾、
  还卡，其余实验继续），基线则先收场（停服务、还卡）再落 FAILED。采 prof 失败不算实验失败（见下）。
- worker 进程被硬杀（内存不足、被人 kill）：没有人能当场回执。**driver 巡视时替它拉起一个**（见 §25.1）：
  通常十几秒内新 worker 就接着处理队列，把死在那条消息上的调用回执掉。driver 不在时才轮到下一条发往这个
  邮箱的消息，或者期限到了由 driver 叫醒 workflow 判超时。期限是 `handlers.json` 里该模块的 `timeout`
  （eval 是 3600 秒）。
- 尝试次数按消息各自计数：前一条失败不影响排在后面的消息，排在后面的消息被同一个 worker 接着处理。
- "重试中 / 无需操作"的说法改准了：还有次数的消息留在原地，下次这个邮箱收到消息时重试；没有新消息时，
  driver 巡视也会为"有信没人处理"的邮箱拉起 worker（§25.1）。

**采 prof 失败不算失败**（同日的另一处改动：`engine.py` 的 `PROF_STEPS`、`ProfSingle` / `ProfMulti` 的
`_prof_failed`）：prof 只是诊断材料，不参与性能判定（判定只认 `eval.final` / `compare`）。`eval.prof`
失败或超时只交给步骤自己：把错误记在 `exp["profiles"][label]`、报一条 bypass 的 `prof_failed`、直接去
`wrap_up`；不算实验失败，也不触发"基线没成 → run 失败"。所以开头那个现象（基线采 prof 时 worker 死了）
现在的结局是：当场回执、用户被告知基线没有 prof 产物、基线照常完成、run 接着走。

### 25.1 worker 被硬杀、调用排队（2026-12-10）

**现象**：两个问题，都出在"一个邮箱一次只跑一个 worker"上。

1. worker 进程被硬杀（不是抛异常）：锁随进程消失，消息还在邮箱里，但没有任何东西会再拉起 worker。要等
   下一条发往这个邮箱的消息，或者等 workflow 的期限到了由 driver 叫醒——eval 的期限是一小时。
2. eval 一次只测一个，几个实验同时申请最终测试就排队。workflow 给每次调用的期限从**发出**时算起，排队
   时间算在里面：排在后面的实验可能还没开始测就被判超时。

   （并行时还有一个误报：排队久了，等锁的 worker 等满 `timeout` 后被记成 `worker_crashed`。）

**怎么判断 worker 活着**：worker 干活期间一直持着它那个邮箱的锁（`<邮箱>/<收件人>/.handler.lock`），进程
死了操作系统会收回这把锁。所以"锁被人持着 = 有 worker 在干"；"邮箱里有信、锁却没人持 = worker 死了"。

| 哪里 | 改了什么 |
|---|---|
| msg 核心 `post_send.py` | `worker_is_active(mailbox, recipient)`：试一下能不能拿到邮箱的锁，拿得到就立刻放掉、说明没人在干。`MessageBus.start_worker(recipient)`：不发消息也能拉起一个 worker，像分离进程那样不等它。 |
| msg 核心 `handler_worker.py` | 等锁等满 `timeout`：安静退出（退出码 0），不再记 `worker_crashed`。邮箱忙不是崩溃，持锁的那个 worker 清完队列会接着处理。 |
| workflow `driver.py` | 每轮巡视查各模块邮箱：有未读、最早那封已经在邮箱里放了 15 秒以上、而且没人持锁 → 重新拉起一个 worker，告诉协调者（`worker_restarted`，retryable，无需操作）。同一个邮箱 60 秒内不重复拉；同一条消息最多为它拉 3 次，之后只告诉一次 `worker_stalled`（fatal，需人工介入）就不再管它。 |
| workflow `waits.py` / `engine.py` | 模块调用的期限从"轮到它"算起：发出时 `deadline = now + timeout × (排在它前面的调用数 + 1)`；前面那条的回执到了，后面的按新的排位提前（只提前，不推后）；超时重发的那条排到队尾重新算。 |

**现在的行为**：

- worker 被硬杀：下一轮巡视（默认 5 秒一轮）加上 15 秒的宽限，新 worker 就起来了。它接着处理队列——死在
  那条消息上的调用，尝试次数已经记在案：eval（`max_attempts=1`）当场回 `exceeded max_attempts=1`、进死信，
  只失败它所属的实验；还有次数的模块从下一次接着重试。
- 串行邮箱同时来几条调用：第一个的期限是发出后 `timeout`，第二个是 `2 × timeout`……第一个测完，第二个
  的期限改成"从现在起 `timeout`"。每个调用都拿到自己完整的一份时间，排队本身不再导致超时。
- 刚到的信不算（它的 worker 可能还在启动）；有人持锁的邮箱不动。

**边界 / 没改的**：

- eval 现在一条消息一个进程、并行测（2026-12-10 用户定，见 §27）；串行模块（resource / compare /
  experience）的排位与期限规则不变。
- 排位只算本 run 发往同一邮箱的调用；同一个邮箱里若有别的 run 的调用排在前面，不在计算内。
- 重拉的记忆（冷却、次数）只在 driver 进程里，driver 重启后重新计数。
- 模块本身起不来（entrypoint 配错、一启动就死）：worker 自己每次启动都会记一条 FATAL（§22），巡视最多再
  重拉 3 次就收手，不会无限拉下去。
- 基线的 `eval.final` 失败仍然等于 run 失败——没有基线就没有参照。

**测试**：

- `tests/test_post_send.py::HandlerAttemptTests`（8 项，在进程内跑 worker）：只有一次机会的 handler 失败当场
  回执、排在后面的消息从零计数、还有次数时留给下次触发、要求重试到最后一次当场回执、worker 死在调用上
  只回执一次且不记 FATAL、没人判定的死信仍记 FATAL、模块的回复不算请求、等不到锁的 worker 安静退出。原有的
  `test_retry_is_bounded_by_max_attempts_and_moves_to_dead_letter` 口径随之更新：第 2 次（最后一次）就回执并
  进死信，原因是真实错误。
- `tests/test_post_send.py::WorkerLivenessTests`（2 项，真子进程）：邮箱的锁能说明 worker 在不在；等锁等不满
  就退出，不记事故，持锁的 worker 把两条消息都处理掉。`StartWorkerTests`（2 项）：不发消息拉起 worker、
  自己就站在这个邮箱的 worker 位置上时不重复拉。
- `tests/test_flow_machine.py`（37 项）里与 §25 有关的是：driver 发现过期的等待并叫醒、巡视一轮就能让
  workflow 到期判定、问人的事永不超时、被取消的等待不重复处理；调用排在后面不会没轮到就被判超时、前面的
  那条回了后面提前、重发的排到队尾（`QueueTests` 4 项单独核对排位的算法）；driver 给死掉 worker 的邮箱重拉、
  刚到的信不管、有人持锁不管、冷却、同一条消息最多 3 次然后只告知一次、workflow 邮箱交给叫醒。
- `tests/test_flow_recovery.py` 6 个场景（真邮箱、真 worker 循环、真 workflow handler、真模块、真 driver，
  只是不起子进程）：基线采 prof 时 eval 的 worker 死掉（只损失 prof，run 接着走）；基线最终测试时 worker
  死掉（收场还卡后 run FAILED）；并行时死 worker 留下的一条调用只失败它自己的实验；死后没有后续消息，
  期限一到由 driver 叫醒判定（巡视不在时的兜底）；worker 被硬杀后由巡视拉起，不等期限；两个实验并行测，
  各自拿到自己的一份时间（§27）。
- `tests/test_worker_restart.py` 1 项（真进程）：真杀掉一个正在干活的 worker → 锁随进程消失 → driver 重拉
  一个新进程 → 两条消息都被处理完，没有记成崩溃。

---

## 26. 仓库精简（2026-12-10）

旧的被动状态机（`WorkflowEngine` 与它那一套 run 状态）在 `src/rsi/flow` 重构后不再被任何活代码使用。
按"从入口可达"核对过（`handlers.json` 的 entrypoint、`python -m rsi.flow`、msg 核心的
`readmsg` / `sendmsg` / `ackmsg`、测试；`rsi/__init__.py` 对旧引擎的再导出不算使用），删掉：

| 删掉的 | 说明 |
|---|---|
| `src/rsi/workflow.py`、`workflow_handler.py`、`state.py`、`contract.py`、`evaluation.py`、`knowledge.py`、`report.py` | 旧被动状态机与它的配套：run 仓库、旧契约、旧评分、旧知识库、报告渲染。新的对应物都在 `src/rsi/flow/`（`contract.py`、`judge.py`、`experience.py`、`phases.py`）。 |
| `src/rsi/cli.py`、`src/rsi/__main__.py`、`run_rsi.py`、`pyproject.toml` 里的 `rsi = "rsi.cli:main"` | 旧 CLI。现在的入口是 `python -m rsi.flow start|drive|status|incidents`；msg 核心的三个命令行保留。 |
| `src/rsi/simple_workflow.py`、`tests/test_simple_workflow.py` | 更早的简化版工作流（已被 `flow` 取代）。 |
| `tests/test_workflow.py` | 旧引擎的测试。 |
| `examples/`（`simple_test/`、`messages/`、`project.yaml`） | 旧示例；示例引用的 `rsi.simple_workflow` 也一起删了。 |

`rsi/__init__.py` 不再导出 `WorkflowEngine`，包的说明改成"文件消息"（workflow 在 `rsi.flow`）。
`tests/test_post_send.py` 里唯一用旧 workflow handler 的用例随之删除——同文件里用 fixture handler 的真子进程
用例覆盖了同样的投递 / 触发 / ack 行为。

保留：`messages.py`、`mailbox.py`、`filelock.py`、`incident.py`、`handler.py`、`handler_worker.py`、
`post_send.py`、`message_cli.py`、`simpleyaml.py`（`flow` 的契约 / 经验 / eval 都在用）、`flow/` 全部、根目录的
`sendmsg.py` / `ackmsg.py` / `readmsg.py`。

全量单测 184 项通过（删掉 14 项旧引擎用例）。

---

## 27. 邮箱并发处理：eval 一条消息一个进程（2026-12-10）

用户的口径："邮箱不是指定了发给谁么？只取自己的不就好了么。eval 本来就可以并行，取了立刻开始发，下一个
消息来了再启动一个进程去发送吧。eval 没有串行限制。其他的可以分析一下，默认串行处理吧。eval 处理的时候，
需要知道处理完了之后，结果应该发给谁，这样就不会乱了。"

**为什么原来会串行**：`post_send` 每次 send 都拉起一个一次性 worker 进程（不常驻），但 worker 的工作是"把
这个邮箱排队的消息逐条处理完"，靠 `peek` 看队头、`ack` 推游标。`peek` 不消费，两个进程同时看队头就会拿到
同一条消息（同一个测量跑两遍、两个 aiperf 打同一个服务）。所以 msg 核心给每个邮箱一把锁，一次只放一个
worker 进去——进程是一次性的，串行来自这把锁。

**改法：一条消息一个进程，认领代替排队。**

| 哪里 | 改了什么 |
|---|---|
| `handlers.json` / `post_send.py` | registration 加 `parallel`（默认 false）。eval 设 true：每条消息都拉起一个进程、不等发送方，也不再拿"这个邮箱已有 worker"去重（对一条消息一个进程没有意义）。其余模块串行不变。 |
| `mailbox.py` | 认领：`claim_next` 在邮箱锁里按顺序找"第一个没人认领的消息"，记一次尝试、写认领记录，并持有**这条消息自己的 OS 锁**（`claims/<hash>.lock`）后返回；`acknowledge` / `reject` 加 `in_order=False`（游标本来就支持乱序 ack，原来只是禁止）；`release_claim` / `unclaimed` 给重试与巡视用。 |
| `handler_worker.py` | 串行邮箱：老路径（拿邮箱锁、按序清队列）。并行邮箱：循环"认领一条 → 处理 → ack"，每条消息的整个处理过程只有它自己占着；进程死了 OS 收回认领锁，消息回到可认领状态——认领不需要过期时间。 |
| `flow/engine.py` | 并行邮箱的调用不排位：期限从发出算（`now + timeout`）；串行邮箱仍按"排在第几位"给期限（§25.1）。 |
| `flow/driver.py` | 巡视对并行邮箱看"这条消息的认领锁空不空"，而不是"邮箱锁有没有人"：有旧消息且没人认领就重拉，有人在测就不动。 |

**回执去哪**：按消息走——`reply_envelope` 把结果发给这条请求的 `actor`（谁发的），并把请求里的 `call_id`
原样带回，所以并发的测量各回各的调用，不会串。

**现在的行为**：
- eval：两个实验同时要最终测试 → 两个进程同时测，各自从发出算一个 `timeout`；先测完先回执，ack 乱序没问题。
- 串行模块（resource / compare / experience）：不变，一个邮箱一次一个 worker、按序处理。
- worker 被硬杀：那条消息的认领随进程消失，下一条发往 eval 的消息起的进程（或 driver 巡视重拉的）会接手；
  `max_attempts=1` 的那条当场回 `exceeded max_attempts=1`，只失败它所属的实验。

**边界**：
- 并发度不设上限（用户明确"eval 没有串行限制"）。多个 aiperf 同时跑会共享客户端的 CPU / 网卡与宿主资源，
  测量会互相扰动；兜底是 `compare` 的 `evaluation.max_cv`（波动超阈值判 BLOCKED）。需要时限流可以再给
  registration 加 `concurrency`。
- 每条消息留一个空的认领锁文件（几字节），ack 后不删（Windows 上删一个可能正被别的进程打开过的文件更麻烦）；
  `claims.json` 里的记录在 ack / reject / 重试时清掉。
- 串行邮箱仍用"邮箱锁"判断 worker 死活，并行邮箱用认领锁判断——两套都只在 driver 的巡视里用。

**测试**：
- `tests/test_parallel_mailbox.py`（9 项）：认领、放回、被杀后接手、乱序 ack（`ClaimTests`）；两个真进程同时
  处理同一邮箱的两条消息、一个被杀另一个接手、已被认领的消息抓不到（`ParallelWorkerTests`）；每条消息都拉起、
  串行邮箱仍会去重（`ParallelSendTests`）。
- `tests/test_flow_machine.py`：并行邮箱的两个调用各拿一份完整期限；driver 对并行邮箱按认领判断死没死。
- `tests/test_flow_recovery.py`：演练用的 handlers.json 与仓库一致（eval 并行），6 个场景全部走并行路径。
- 全量单测 195 项通过。

---

## 28. 流程卡住之后怎么修（2026-12-10 已实现）

**问题**：前面 27 章让"卡死"从"静默挂着"变成"有事故、有回执、有分级"。但事故到人手里之后没有正规修法：
修了什么、为什么这么修、在哪条分支上、验没验过，全散在会话记录里；救完一个 run，下一个 run 遇到同一类问题还要从头查。
状态更是没人敢碰——`state.json` 是流程唯一真相，手改一次就再也说不清"卡住"和"改错"哪个先发生。

**做法**：把"修"变成三件可回看的事——**判责**、**一次 run 一条分支**、**一本只追加的修复账本**，
外加一个**受控的状态修改接口**。动作与判断写在技能里（`skills/transaction/repair-flow`），机制全在 Python：

| 东西 | 落在哪 | 谁拥有 |
|---|---|---|
| 修复动作与判责规则 | `skills/transaction/repair-flow/SKILL.md` + `references/framework-map.md` | 技能（人评可改） |
| 修复账本 | `<workdir>/.rsi/flow_runs/<run_id>/repairs.jsonl`（只追加） | `flow/repair.py` |
| 修复分支 | `repair/<run_id>`，一次 run 一条，多次修复累积提交 | `flow/repair.py`（git 操作） |
| 状态修改接口 | `python -m rsi.flow repair state get\|set` | `flow/repair.py` |
| 页面呈现 | 事故页「本 run 的修复记录」 | `flow/ui/`（只读投影） |

### 28.1 判责与门禁

- **先判"环境问题还是 hongteng 的问题"**：只有 hongteng 的代码问题才改代码；环境问题（卡被占、驱动/镜像/权重、网络、被 OOM 杀、
  工具没装）**记一笔 `--blame env --status skipped` 就结束**，页面显示"判为环境问题不修"。这条是技能的硬规矩，不是建议：
  环境问题去改代码只会把真问题盖住。
- **只在重试耗尽之后才动手**：同一条消息的 `attempt` 用满 `max_attempts`、或同一来源连续 `retryable` 到阈值（默认 3）、
  或 driver 报 `worker_stalled`。§22 的自动重试是设计的一部分，抢在它前面改代码等于把重试废掉。

### 28.2 修复账本（`repairs.jsonl`）

一处修复一条记录，一次 run 可以有 N 条，都在同一条分支上。字段：
`repair_id / run_id / at / blame / level / status / symptom / where / cause / action / verification / resumed / files / branch / commit / operator / state_changes / warnings`。

- `blame`：`hongteng` / `env`；`level`：`L1` 运维（重启/重发/重拉）/ `L2` 代码（分支上改）/ `L3` 状态（走接口）；
- `status`：`open → fixed → verified`，另有 `skipped`（判过、不修）与 `escalated`（需人决定）；
- `verification` / `resumed` 是"真的修好了"的证据：验了什么、流程怎么续上的；
- 追加写、取锁、`repair_id` 按已有记录里的最大值 +1（删不掉也不会重号）；坏行跳过，不让一行坏了整份读不出。

### 28.3 状态接口的三条边界

`repair state set --set path=value` 是唯一被支持的改法，它做三件事：

1. **拒写**：此刻 `workflow` 邮箱的锁被占着（有 worker 正在处理消息）就拒绝——否则下一次落盘会把改动盖掉；确认要抢改才 `--force`；
2. **核对确实变了**：改前等于改后直接报错，不做"看起来成功了"的空写；
3. **记账**：改前/改后写进 `state_changes`，并自动追加一条 `L3` 记录（不用手记）。

两个刻意不做的动作：

- **默认不动 `state_version`**：它是消息关联用的，在途 agent 任务的 `COMPLETION` 带着它；自增会让这些回执被判
  `stale completion state_version`，等于把在途任务全废掉。只有"故意放弃在途任务"时才 `--bump-state-version`。
- **不创建中间层**：末段可以是新键（补一个字段），中间段必须已存在——不做"顺手创建整棵子树"，那通常意味着改错了地方。

改完若还有在途等待，回执里带 `warnings` 提醒去看等待簿（被留在旧状态上的等待可能再没人接）。

### 28.4 页面

事故页底部「本 run 的修复记录」，数据只来自 `repairs.jsonl`：

- 摘要一行：共 N 条、代码修复 x 条、状态接口 y 条、判为环境问题不修 z 条、未收口 w 条、分支徽标；
- 表格：编号 / 时间 / 归责 / 手段 / 状态 / 现象 / 关联（阶段·实验·步骤·消息类型）/ **分支 · 提交**；
- 每条展开：根因、处置、验证、流程怎么续上的、改动文件、状态改动（改前 → 改后）、`warnings`。

观察台仍然是只读的：它只多读一份 `repairs.jsonl`（和 `state.json` / `incidents.jsonl` 同属 run 账本目录），
不 import 任何写路径，不取锁。SSE 的盯盘文件与静态快照的 `snapshot_key` 都把它算进去了，所以"记一条就能在页面上看到"。

### 28.5 边界（明确不做）

- **不改判定器**：`compare` / `judge` 的门槛与算法、契约 `evaluation` 段、任何 gate——修流程 bug 不得顺手改"算不算数"的定义；
- **不改契约语义、不改历史证据**：`incidents.jsonl` / `compare_results/` / `RESULT.md` / `repairs.jsonl` 只追加；
- **不用接口美化结论**：把 FAIL 改成 PASS 比卡住严重得多，救不活就 `escalated` 或重开 run；
- **不自动修**：技能规定 L3 必须人批；判责不清时问人，不猜。

### 28.6 测试

- `tests/test_repair.py`（30 项）：账本追加与编号、坏行容错、Markdown 渲染含分支/提交；`repair/<run_id>` 分支只建一次
  且可复用、非 git 目录明确报错；状态接口改嵌套路径并记 delta、默认不动 `state_version`、空写与未知路径被拒、坏 `blame` 被拒、
  worker 处理中拒写且 `--force` 可闯、在途等待给 warning、新字段可补而中间层缺失报错；CLI 的 `add/list/state get/state set/begin`
  端到端（含 env 归责默认 `L1`+`skipped`、带 BOM 的 `state.json` 照读）；事实层 `read_repairs` 与 `Context.repairs`；
  `repair_rows` / `repair_summary` 与事故页渲染（有记录时显示现象/分支/提交，无记录与环境问题时给出对应说法）。
- 全量 316 项通过；`tests/test_mailbox.py` 的 2 项失败为改动前既有（`readmsg.py` 子进程 stdout 为空），与本轮无关。

---

## 29. 诊断与实验卡的契约化（2026-12-10，P0-1 / P0-2）

**问题**（评审提出、已核对属实）：`se.plan_round` 的 outputs 只有 `analysis_report / experiment_cards / code_repo / cited_experiences / failure_tags`，`steps.py` 对这一步只有两条规则（报告非空路径、卡数对得上）。`Signature` / `Diagnosis` 只活在 `diagnosis-method.md` 正文里，回执里没有、引擎也不查；`experiment_card` 仍是 8 个自由文本字段，没有诊断外键、没有机制、没有改动面、没有量化预测、没有等价性、没有回滚。结果是：**提示词要求了，契约层没承载，agent 只要交一份 md 加 N 张卡就能过**。

同一批修掉三个"结构看着有了、其实没查"的洞：

1. `check_fields` 只对 `list[记录名]` 递归，单值记录字段（复盘的 `merge_experiment`）只判"是不是对象"，里面的字段一个都没校验；
2. `_skeleton_value` 把记录给成 `{}`，agent 照抄空对象就能过必填校验；
3. 记录类型之间不能互相引用（`_load_types` 一次遍历，`experiment_card` 引用写在它后面的 `change` 直接加载失败）。

**改法**：

- 类型层：`_types.json` 新增 `change`（surface 四选一 + scope）、`prediction`（metric / direction / low / high）、`equivalence`（level / evidence）、`ref`（skill | experience）、`signature`、`diagnosis`、`alternative`、`merge_card`；`experiment_card` 增加 `diagnosis_id / mechanism / change / prediction / equivalence / fallback / probe_first` 七个必填与 `confounds / refs` 两个可选。记录名先占位再解析，允许记录互相引用。
- 校验层：`check_fields` 对单值记录也递归（`experiment_cards[0].prediction.metric` 这种路径能报出来）；`_skeleton_value` 把记录展开成它自己的必填骨架；`io_spec` 新增 `records`（把用到的记录类型逐字段下发，agent 不用去翻文档），`render_markdown` 同样列出嵌套记录。
- 规则层（4 条新规则，都走"退回重传"而不是让 run 失败）：
  - `reported_paths_exist`：`analysis_report` 与 `profile_refs` 必须真实存在（相对路径按工作目录解析）——**路径是唯一能核的硬证据，只查"非空字符串"等于没查**；
  - `diagnosis_is_complete`：`alternatives` 至少两个，`ruled_out` 条数与 `status = ruled_out` 的备选一一对应；
  - `next_cards_need_diagnosis`：复盘给下一轮卡时必须同带 `signature` / `diagnosis` / `profile_refs`；
  - `cards_match_diagnosis_and_contract`：卡的 `diagnosis_id` 必须在已知诊断里（`state.diagnoses` + 本次回报），`change.surface` 必须在契约 `optimization.allowed_surfaces` 内，`prediction.low ≤ prediction.high`。
- 状态与上下文：`state.diagnoses[diagnosis_id]` 记下每轮诊断（`phases.record_diagnosis`），`spec_check._context` 给规划/复盘补 `workdir`、`known_diagnosis_ids`、`allowed_surfaces`。
- `merge_experiment` 换成 `merge_card`：合并实验不是诊断驱动的优化，只有 `title / cards / merged_exp_ids` 必填，不套 `diagnosis_id` 那套。
- 技能：`plan-round` / `review-round` 的字段表与回报样例改成结构化写法，并写明"正文写判读标准、JSON 写结构化结论"。

**没做的**（有意）：`cards` 之和 > `pool.capacity` 仍是提示词要求，没有做成硬规则——现有的测试契约正好是"2 张卡 / 池容量 2"，把 `>` 变成硬校验会把"两个实验各占一卡并行"这种合法计划判成违规。它是调度启发式，不是正确性不变量，留给下一批（改成 warning 或按 `>=` 重新定语义）。

**代价**：契约硬化后 SE 不合规会被退回，连续 3 次用完 → 这一步失败 → run 失败。这是设计意图（§23.5），但要配合 `io_spec.skeleton` + `records` 的下发与技能样例，否则头几轮会空转。

**测试**：新增 9 项（`test_steps.py`）覆盖单值记录递归、骨架展开与 `records`、`merge_experiment` 内部校验、改动面白名单、诊断外键、预测区间倒挂、诊断完整度、路径存在性、下一轮卡要诊断；夹具集中在 `tests/plan_fixtures.py`（卡片/诊断/合并卡 + 写真实的报告与 prof 文件），四个流程测试改用它。全量 326 项通过。

---

## 30. L7 证据层与自进化流程（2026-12-10；新流程独立于调优主流程）

**问题**：自进化要"吃掉之前的工程信息和当时版本的代码"，但这些信息此前只有 `state.json` 账本、
`incidents.jsonl`、邮箱原文和每实验 `RESULT.md`——**都是叙述，不是可复算的记录**。缺三样东西：
每个实验当时的**代码版本**（只有 branch/worktree 名字，分支会漂、worktree 会清）、**成本**
（卡时/墙钟从来没记）、以及"检索→命中→引用→采纳→结局"的**连链**。拿叙述喂元层，只会把
一个偏见放大一轮。所以先补 L7，再把自进化做成一个独立的、只读证据的流程。

### 30.1 L7 证据层（唯一动到调优流程的地方：纯追加写）

**落在哪**

| 位置 | 内容 |
|---|---|
| `src/rsi/flow/evidence.py`（新增，零业务 import） | `Ledger`：绑定 `<run>/evidence/`；`snapshot(state)` 给引擎留底；`code_version(path)` 采 commit/分支/未提交行数/diff；`library_revision(root)` 用内容算经验库修订；`payload_view` / `payload_digest` |
| `flow/engine.py` | 两个挂钩：`create_and_start` → `Ledger.begin`（run 起点）；`handle` → `Ledger.record_handle`（每条消息一次） |

**八个证据流**（都在 `<workdir>/.rsi/flow_runs/<run>/evidence/`，一行一条、写完 fsync、只追加）

| 流 | 谁写 | 留什么 |
|---|---|---|
| `run.jsonl` | run 起点 | run_id、workdir、workspace_mode、roles、spec_version、契约 sha256 与字段名 |
| `version.jsonl` | run 起点 / 需要时 | `workflow`（hongteng 仓库 commit + 分支 + 未提交行数 + diff 摘要 + `diff_path`）、`library`（条目数 + 内容修订） |
| `step.jsonl` | 每条出站消息 | message_type、recipient、task_id/call_id、operation、exp_id、载荷 sha256 + 字节数 + 可读摘要（`view`） |
| `reply.jsonl` | 每条进来的消息 | kind、message_type、actor、ok、错误摘要、载荷 sha256、**回执延迟**（从等待的 `sent_at` 算） |
| `transition.jsonl` | 阶段 / 实验步骤变了 | owner（`run` 或 exp_id）、from → to、by（哪条消息推进的） |
| `outcome.jsonl` | verdict / decision 变了 | 判定、决定、理由码、候选与对照的中位 QPS、门槛 |
| `cost.jsonl` | 拿到卡 / 发出还卡请求 | alloc_id、card_count、机器与卡号（卡时由读侧配对算） |
| `round.jsonl` | 轮次变了或一批实验登记了 | 这一轮出了哪些卡（标题/类型/对照/分支/卡数）、诊断 id、分析报告、当下的 main |

**三条不变量**

1. **只追加**：不改历史行；同一份载荷重复出现也只是多一行。
2. **agent 不可写**：只有 engine 调它，agent 在邮箱与任务里够不到这个目录。
3. **写不进去不影响流程**：`Ledger.append` 吞掉 `OSError`，只往 `evidence/errors.jsonl` 记一笔；
   调优流程不因为证据盘坏而失败。

**两个口径（报告里照抄）**

- **卡时** = 拿卡记录 → 还卡请求（或 `released_at`）的时长 × 卡数；没还卡的按"现在"算并标开放。
  还卡按**发出归还请求**那一刻算（实际释放早不到一秒；归还失败的会重发，同一 `alloc_id` 只认第一次）。
- **体积**：jsonl 一行只留摘要 + sha256；完整 diff 落 `evidence/diffs/<kind>-<sha8>.patch`
  （>512KB 只留摘要）。实测一个 96KB 的工作区 diff 变成一行 703 字节的版本记录 + 一个 patch 文件。

**"当时版本的代码"怎么拿到**：`version.jsonl` 的 `workflow` 记录带 commit、分支、未提交行数、
diff sha256 与 patch 路径；实验侧的分支/worktree 在 `round.jsonl` 的卡里（`branch_from`）与
`transition.jsonl` 里。两者合起来能复原"那一轮跑的是哪一版流程 + 哪一个分支"。

### 30.2 自进化流程（`src/rsi/evolve/`，不改流程一行）

**它是另一个流程，不是流程里的一步**：只读证据、只写自己的目录、不被调优流程调用。

```
python -m rsi.evolve scan    --workdir <workdir>   # 汇总 + 跑规则 → runs.json / findings.json
python -m rsi.evolve report  --workdir <workdir> [--proposals]   # Markdown 报告（+ 提案）
python -m rsi.evolve propose --workdir <workdir>   # 只要提案
python -m rsi.evolve status  --workdir <workdir>   # 看提案与上次扫描
```

**产物全在 `<workdir>/.rsi/evolve/`**：`runs.json`、`findings.json`、`reports/report-<时间>.md`、
`proposals/<proposal_id>.json`。

| 模块 | 只管 |
|---|---|
| `read.py` | 容错读 JSONL / state.json / `compare_results/` / 经验库条目；坏行跳过并计数 |
| `scan.py` | 跨 run 汇总：轮次、实验、判定分布、卡时/墙钟、失败分布、引用与结局、噪声 |
| `rejudge.py` | 同一样本"宽松判 vs 严格判"：逐对取对数比 → 中位数 → 固定 seed 的 bootstrap 区间；n<6 标 `low_n` |
| `findings.py` | 三类优化点（流程 / 工具 / 经验），阈值集中在本文件，每条都能指回具体 run/exp |
| `propose.py` | 按桶起草提案：`trial_only`、必带回滚、想动判定器/门槛的直接拒 |
| `report.py` | Markdown 报告（总账、每个 run 的账、噪声与重判、经验引用、优化点、提案、口径与边界） |

**三类优化点（各自的最小证据）**

| 桶 | 规则举例（阈值在 `findings.py`） | 靠哪份证据 |
|---|---|---|
| 流程 | 连续 ≥2 轮无采纳；INCONCLUSIVE/BLOCKED 占比 ≥40%；同一理由码 ≥3 次；失败 ≥6 次；单轮墙钟中位数 >3h | `outcome` / `round`（`at` 差分）/ `reply.ok` |
| 工具 | 某模块反复失败 ≥3；BLOCKED ≥2；prof 与失败同现；候选侧 CV 中位数 >3% | `reply.actor` / `outcome.verdict` / `step.message_type=eval.prof` / `compare_results` |
| 经验 | 被引用 ≥3 次且采纳 0；引用后 REJECT ≥70%；库里 ≥50% 从未被引用；**重判出现"宽松判 PASS、严格判不 PASS"** | `step.view.experience_ids` + `outcome` + 经验库目录 + `rejudge` |

**四条红线（写进代码，不靠自觉）**

1. 提案一律 `promotion=trial_only`，已验证版要另一次人工评审；
2. 改动里出现 `judge.py` / `compare.py` / `compare_records` / `policy_from_contract` /
   `min_qps_improvement_ratio` / `max_cv` 的提案**直接丢掉**（判定器不在可写面）；
3. 每条提案必带回滚点（代码 commit / 库 revision）；
4. 不改 `state.json`、不发邮箱消息、不碰在跑的 run（`test_evolve.CliTests` 有断言）。

**为什么重判只当嫌疑**：它比的是"同一批样本两种判法"，n=3 对的区间很宽，所以只标 `low_n`；
真实的假采纳率要靠"同批对照哨兵 + 库版本交替"累积，那两件**还没做**。

### 30.3 Web：观察台新增两页（只读）

| 页面 | 内容 | 服务谁 |
|---|---|---|
| `/r/<run>/evidence`「决策证据」 | 这本账（步/回执/迁移/失败/卡时/还开着的分配/墙钟）、版本、成本、判定与决定、每轮决策点（卡与对照）、最近 60 条出站、40 条回执、40 条迁移 | 人审 + 复核某个结论 |
| `/r/<run>/evolve`「自进化」 | 扫描总账、三类优化点、待评审提案（含回滚）、最近一份报告原文 | 人评提案 |

实现：`ui/evolve_pages.py`（只读渲染，不做第二遍计算），注册进 `server.PAGES` 与
`snapshot.MAIN_PAGES`（静态快照也带上）；导航新增「元层」组。这两页没有按钮——观察台只显示，
不替人做决定。依赖方向是 `flow.ui → rsi.evolve` 单向。

### 30.4 边界与没做

1. **没有清理策略**：证据按 run 累积，长期跑要按 campaign 归档/压缩（未做）。
2. **工具类"指标取不到"是代理判断**：`reply` 只留了错误摘要、没把 `error` 原文提供到读侧，所以
   现在按"哪个 actor 失败几次 + prof 与失败是否同现"判，不做关键词分类。
3. **漂移还量不出来**：同批对照哨兵（每批重测一次 champion）与库版本交替未做，所以跨天/跨机
   漂移目前只能从 `compare_results` 的 CV 分布间接看。
4. **提案不会自动落地**：`EVOLVER`（能不能自己改代码）尚未确定；当前只有"起草→人评"。
5. **L7 之前的老 run 没有证据**：`evidence/` 是 2026-12-10 之后才写的；旧 run 只有
   `state.json` 与邮箱原文，页面会明说"这个 run 还没有证据"。

### 30.5 测试

- `tests/test_evidence.py`（12 项）：账本写不进去不抛异常、载荷摘要与截断、快照字段、
  run 起点（版本 + 起始迁移）、契约到达那一刻记指纹、完成回执拆 `output` 再取可读字段、
  每步留痕（步/回执/迁移）、回执延迟来自等待记录、拿卡与还卡各记一条、判定落成 outcome、
  轮次上下文带本轮的卡。
- `tests/test_evolve.py`（16 项）：扫描（卡时、判定分布、引用与结局、坏行容错）、规则命中与
  "没数据不响"、配对区间与严格判定、重判一致性统计、提案（每桶一条 / 一律 trial_only /
  想动判定器被拒 / 幂等保存）、CLI 四个子命令只写 `evolve/`、两页渲染（含无证据时的话术）。
- 全量单测 **355 项通过**（含原有用例无回归）。
