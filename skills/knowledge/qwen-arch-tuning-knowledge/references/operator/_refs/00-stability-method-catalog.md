# 工程稳定性优化措施总目录

本目录完整汇总 `qwen38_optimization_worklog.md` 中与“可复现、正确性、运行稳定、
回退、配置一致和可观测验证”直接相关的措施。纯粹为了降低算子耗时、但没有稳定性
契约的条目不在这里重复展开。

## A. 版本、构建和配置

| Worklog | 方法 | 稳定性目的 | 详细 reference |
|---|---|---|---|
| §5、§E | ancestry + symbol + mechanism 三重核对 | 防止把其它分支 commit 当作当前能力 | [01](01-build-reproducibility.md) |
| #80、`0162f7fe0` | `CONFIGURE_DEPENDS`、源复制和 binary `DEPENDS` | 防止增量构建沿用陈旧 `op_kernel` | [01](01-build-reproducibility.md) |
| §1.4.5 | 脚本/env/profile 逐项对照 | 防止运行环境无法复现 profile | [02](02-config-profile-consistency.md) |
| #67、#68、#75 | 未登记 env、实验开关和 profile 证据 | 让隐藏开关变成可审计配置 | [02](02-config-profile-consistency.md) |

## B. 算子门控与保护性回退

| Worklog | 方法 | 适用/保护 |
|---|---|---|
| #54 | `CloudMoeFusion` 三条件门控 | decode-only + MC2 + W8A8；否则原 MoE 链 |
| #56 | GDN recurrent V2 + `ImportError` 回退 | v2 不可用时回退 v1 |
| #57 | GDN fused norm/outproj eligibility | 固定 M/head/stride/BF16/无 bias |
| #59 | QSA D-head 新约束显式化 | `compress_ratio==4`、`token_topk==2048` |
| #60 | QSA store 多目标发射 | slot/rows 不一致时不写并顺序回退 |
| #62 | QSA per-request metadata grid | query 跨度 `≤16` 才启用 |
| #64/#65 | HC join/F5 软门控 | 命中不足时保留原 Add/Cast |
| #67 | masked embedding 越界保护 | vocab 范围掩码和越界安全 |
| #69 | LI direct metadata | decode-only，其他路径回退 |
| #73 | QSA page table `>176` 回退 Triton | 避免 native tiling EZ1008 |
| §3.4.6 | PLE/OPF 输入条件和异常回退 | .so 缺失、非 RGB、超尺寸、kernel error |
| §3.6.3 | 首次融合异常后 layer 级禁用 | 避免每步反复失败 |
| [03](03-operator-eligibility-fallback.md) | 统一门控/异常/回退模板 | 以上措施的复用规范 |

## C. P/D、KV、state 和 page 契约

| Worklog | 方法 | 稳定性目的 | 详细 reference |
|---|---|---|---|
| #1、§3.1.1 | PD TP 异构 head/block 映射 | P TP8/D TP4 不因隐含同构假设出错 | [04](04-pd-kv-layout-contract.md) |
| #2、§3.1.2 | 首 token KV injection + `need_truncate` | 防止过早读取和残留 block | [06](06-mtp-and-first-token-safety.md) |
| #13、§3.2.6 | Mamba prefill checkpoint | 末 chunk 不强制错误切分 | [04](04-pd-kv-layout-contract.md) |
| #47/#48、§3.4.1 | pad factor、独立 K region、page tile | 防止 K/SSM 地址别名和非法 page | [04](04-pd-kv-layout-contract.md) |
| `383ea8268` | KV OOM 和 block size 修复 | 预算、传输粒度和 worker 一致 | [04](04-pd-kv-layout-contract.md) |
| `51c44e6a7` | runtime 读取 QSA head/page width | 防止 TP4 固定 TP8 tiling 越界 | [04](04-pd-kv-layout-contract.md) |
| `88ac3d79a` 等 | Mamba last full page 保留 | 防止 prefix cache 少一整页 | [04](04-pd-kv-layout-contract.md) |
| `71ea580a2` | `block_indices_cumsum` 对齐 `BLOCK_T` | 防止尾块越界 | [04](04-pd-kv-layout-contract.md) |

## D. 传输、MTP 和图捕获

| Worklog | 方法 | 稳定性目的 | 详细 reference |
|---|---|---|---|
| `98a246753` → `9ebed298f` | 3 次重试、全量重传、空值守卫、降级 | 防止 transfer failure 楔死 | [05](05-kv-transfer-reliability.md) |
| #3、#8 | cache-only/skip spec tokens | P 不执行不被 D 消费的 draft 工作 | [06](06-mtp-and-first-token-safety.md) |
| §3.1.3 | P/D MTP method、权重、KV spec 契约 | 防止 acceptance=0 的静默错误 | [06](06-mtp-and-first-token-safety.md) |
| #7、§3.2.2 | 不嵌套 capture、padding 清零 | 防止 graph capture error 和脏数据 | [07](07-graph-capture-stability.md) |
| `419a76db7` | 首 token reuse 保持 FULL decode graph | 防止 400–600 ms eager 尖峰 | [07](07-graph-capture-stability.md) |
| `421f99b7d` | `metadata_lens` off-by-one 修复 | 防止 FULL graph decode 打挂 | [07](07-graph-capture-stability.md) |
| `c89b08b1e` | 按因果性选 sparseMode | 防止 capture 错误稀疏分支 | [07](07-graph-capture-stability.md) |
| #6、#9、#14 | zero-bubble、draft metadata 多流、D2H overlap | 减少同步气泡并保持 event 依赖 | [08](08-async-stream-and-probe-safety.md) |
| `0e206f391` | probe 在 model build + barrier | 防止运行期 EI0006/hang | [08](08-async-stream-and-probe-safety.md) |
| `eedfd66a9`/`1f79e7b2b` | dflash 与 MTP metadata 分流 | 防止错误补零/clamp 和 AIVEC trap | [06](06-mtp-and-first-token-safety.md) |

## E. 多模态和服务生命周期

| Worklog | 方法 | 稳定性目的 | 详细 reference |
|---|---|---|---|
| #52 | OPF 一次遍历 + HF 回退 | .so/输入异常不影响服务 | [09](09-mm-sidecar-and-service-health.md) |
| #53 | sidecar 异步预处理 + 进程内回退 | sidecar 失联不阻断推理 | [09](09-mm-sidecar-and-service-health.md) |
| `8e228559a` | resize 合并、cache mismatch 告警、watchdog 感知 | 降低多模态尾延迟和误报警 | [09](09-mm-sidecar-and-service-health.md) |
| `8616c3883` | `/health` 接入 `npu_status.yaml` | 对外暴露节点故障 | [09](09-mm-sidecar-and-service-health.md) |
| `a69b5fab4` | SHM 引用计数回收 | 防止无条件 clear crash | [09](09-mm-sidecar-and-service-health.md) |

## F. 只作为稳定性回归资产的同期 bug 修复

下列条目在 Worklog 中明确标注为“不计入优化”，但必须加入回归矩阵：

| 问题 | commit | 回归场景 |
|---|---|---|
| dummy run 触发 cloud kernel crash | `12780aac4` → `acd7c0733` | DP>1、dummy run |
| 并发 5k 长文输出乱码 | `f05be04dc`、`330329a24` | Mamba checkpoint/prefix cache |
| PLE/QSA/state cache 兼容修复 | `1d09e6650` | 旧内部格式、QSA cache 容量、跨组 state |
| D/P 节点打挂 | `7a50e58aa`、`c81c5f498` | 调度、多模态启动 |
| `prompt_len + max_tokens` 校验恢复 | `b61f0d9d0` | 超长请求 |
| GDN full-stream fused BA 参数契约 | `8c4b1ceb6`、`702c1c816` | FULL/breakable capture |
| 无 spec-decode 时跳过 Mamba state 拷贝 | `0357f5367` | recompute 路径 |
| 首 token reuse 与 FC 冲突 | `f7ffb04e0` | FC 请求 |

这些修复不能直接计入性能收益，但 candidate 必须不重新引入它们。

## 使用方式

1. 先在本目录选择一个主方法；
2. 读取对应 reference 的四个必备字段：原理、条件、实现位置、性能证据；
3. 将其它条目标为 `DEFERRED_METHODS` 或 `REGRESSION_CASES`；
4. 用 [10-validation-and-attribution.md](10-validation-and-attribution.md) 统一验收。
