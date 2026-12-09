# CANNBot skill 引用表（推理调优用）

只列本系统用得上的；表外的与推理调优无关（HCCL 算法开发、SHMEM、端侧、文档、后训练等）。
全部已装在用户级 `C:/Users/liucj/.zcode/skills`（2026-12-09：211 个 cannbot 技能 + 3 个原有非 cannbot 技能）——主 Agent 与 subAgent 都能按名字直接加载。“版本”列：`cannbot-src` = 源码仓库 `cannbot-src/cannbot-skills`（提交 `490115a`）里有；`另一版本` = 该提交里没有、随本机安装带来（如 `msagent-profiler-breakdown`）。

## A. 分析（整体判断，SE 最常用）

| 用途 | skill | 一句话 | 版本 |
|---|---|---|---|
| 拆 prof 的 DB | `msagent-profiler-breakdown` | 算子实测对比理论下界、设备空泡占比、通信与计算重叠 | 另一版本 |
| 逐层耗时与异常层 | `model-infer-perf-breakdown` | 切 `kernel_details`，出逐层 wall / bubble，指出异常层 | cannbot-src |
| 芯片能力 | `npu-arch` | 型号映射、代际算力/带宽、支持哪些低精度格式 | cannbot-src |
| 理论下界与方案比较 | `ops-theoretical-performance-estimation`（含 `ops-opmodel-toolkit`） | Roofline 估算与 OpModel 建模 | cannbot-src |
| 按 shape 估下界并排序 | `ops-perf-routing-plan` | 不同 shape 的下界与优先级 | cannbot-src |
| 并行策略判断 | `model-infer-parallel-analysis` | 推荐 TP / EP / DP 配置 | cannbot-src |
| 图的显存与流 | `ge-memory-analysis`、`ge-stream-log-analysis` | 显存占用与复用、逻辑流到运行时流的映射 | cannbot-src |
| 候选方案是否靠谱 | `ascendc-performance-best-practices` | 按算子族与芯片代际组织的优化参考库 | cannbot-src |
| 闭环与收益排序的方法参考 | `model-recommend-optimization-loop`、`model-recommend-fusion-planning-estimation` | 推荐模型场景的闭环与 Roofline 判 bound 方法，只借方法不套流程 | cannbot-src |

## B. 引擎与运行时（改框架 / 启动参数）

| 用途 | skill | 一句话 | 版本 |
|---|---|---|---|
| KV cache | `model-infer-kvcache` | KVCache、PagedAttention、MLA、FA 改造 | cannbot-src |
| 融合算子替换 | `model-infer-fusion` | 识别可替换成 torch_npu 融合算子的模式 | cannbot-src |
| 图模式适配 | `model-infer-graph-mode` | 把 PyTorch 推理模型适配到 npugraph_ex 或 GE 图模式 | cannbot-src |
| npugraph_ex 配置与缓存 | `torch-npugraph-ex-knowledge` | 模式配置、优化与缓存 | cannbot-src |
| 图性能诊断 | `torch-npugraph-ex-performance-diagnosis` | 审计冗余拷贝与 reinplace 未命中 | cannbot-src |
| 图编译 / 运行报错 | `torch-npugraph-ex-compile-error-diagnosis`、`torch-npugraph-ex-runtime-error-diagnosis` | 断图、捕获失败、replay 报错 | cannbot-src |
| 多流 | `model-infer-multi-stream` | DAG 拆解、切流控核、假并行排查 | cannbot-src |
| SuperKernel | `model-infer-superkernel` | Decode 阶段的二进制融合 | cannbot-src |
| 权重预取 | `model-infer-prefetch` | 访存受限的 MatMul / GMM 加预取 | cannbot-src |
| 并行切分实施 | `model-infer-parallel-impl` | 切分、通信组、权重转换落地 | cannbot-src |
| 图层融合分析 | `ge-inductor-autofuse-analysis`、`ge-fusion-pass-skill` | 自动融合对比、融合 Pass | cannbot-src |
| 运行时排障 | `model-infer-runtime-debug` | 超时、HCCL 错误、OOM、崩溃、卡死 | cannbot-src |

## C. 采集（基线与实验测量）

| 用途 | skill | 一句话 | 版本 |
|---|---|---|---|
| 采集规范 | `model-infer-profiling` | `torch_npu.profiler` 的正确用法（数据怎么来的） | cannbot-src |
| 标准可比计时 | `ops-profiling`（含 `msopprof-visualization`） | msprof 上板采集、对比测试、MFU / MBU 分析 | cannbot-src |
| 自定义算子对标 | `torch-ops-profiler` | 算子对标杆 | cannbot-src |

## D. 精度与量化

| 用途 | skill | 一句话 | 版本 |
|---|---|---|---|
| 量化产物接入与收益评估 | `model-infer-quantization` | compressed-tensors 方案接入、权重加载、生效验证、收益评估 | cannbot-src |
| 精度问题定位 | `model-infer-precision-debug`、`ascendc-precision-debug` | KVCache / FA 相关精度；单算子超差定位 | cannbot-src |
| 精度验收标准 | `ops-precision-standard` | 按 dtype 定义 atol / rtol | cannbot-src |

## E. 排障与环境

| 用途 | skill | 一句话 | 版本 |
|---|---|---|---|
| 环境检查 | `ascendc-env-check`、`cann-env-setup` | 设备、CANN 配置、依赖；安装与排障 | cannbot-src |
| 通信环境检查 | `hccl-env-check` | 只读检查 HCCL / HCOMM 就绪度 | cannbot-src |
| 设备检查 | `tool-npu-check`、`tool-msnpureport`、`tool-asys` | 内存与同步检查、黑匣子日志、一键故障收集 | cannbot-src |
| 故障诊断 | `tool-msaicerr`、`ascendc-crash-debug` | AI Core Error、错误码与卡死 | cannbot-src |
| 查知识库 / 样例 | `knowledge-query`、`samples` | API、算子、模型、排障证据；cann-samples 样例 | cannbot-src |

## F. 算子开发（只有实验卡允许 `operator` 面时才需要）

`ops-simulator`（精度/性能仿真，不占卡）、`triton-*` / `tilelang-*` / `catlass-*` / `ascendc-tiling-design` 等完整清单见 cannbot 仓库 `ops/` 目录。**不要为了“试试看”去改算子**——先确认契约 `optimization.allowed_surfaces` 里有 `operator`，且实验卡写明了改动范围与回滚。

## 用法提醒

- 技能名和版本对不上时先核对安装的那份（见 `README.md` 的来源与版本）。
- 某个技能的测量方法、容差、负载若与我们的契约/需求冲突，一律以契约和 workflow 下发的参数为准。
