# QSA Prefill 基线、精度与性能验收

## 1. Baseline 记录

必须保存：

- 服务启动命令；
- `vllm bench serve` 命令；
- msprof 命令；
- 环境变量；
- 版本和 NPU 信息；
- 原始结果、原始 profile 和解析脚本版本；
- warmup、正式请求数、seed；
- 输入输出 token 数、batch、并发、TP、dtype。

## 2. 性能指标

### 服务级

- TTFT P50 / 平均 / P99；
- Prefill token/s；
- request/s；
- 首 token 是否等待 MTP；
- graph hit / eager fallback。

### 算子级

- `QsaCubeAttention`；
- FIA / GBSA 的真实 kernel；
- `CloudQsaProlog`；
- `CloudQsaCompressGemmaNormMrope`；
- `CloudLightningIndexerV2`；
- 每 fw 调用次数；
- shape 变体和总耗时。

### 资源级

- Cube/MAC、Vector、MTE2；
- HBM / L2；
- block 数和 DMA 粒度；
- HCCL、AICPU、AG/RS；
- Free、Overlapped、Communication(Not Overlapped)。

## 3. 精度矩阵

| 维度 | 最低覆盖 |
|---|---|
| 输入 | 固定、随机、极值、零值 |
| shape | 短序列、2048、长序列、边界长度 |
| batch | 1、典型 batch |
| page | 128、384（若支持） |
| head | shared-KV、非 shared-KV、边界 head |
| TP | TP4、TP8（实际部署涉及者） |
| 路径 | optimized、fallback |
| dtype | BF16 输入，必要时 FP32 累加 |

## 4. 对比规则

统一：

- 误差口径；
- profile 聚合规则；
- `ms/fw` 而不是混用总时长；
- Prefill forward 和 Decode step；
- 计算、AICPU 壳、HCCL、AivKernel 分段。

Worklog 特别指出：

- 1118/1125 P 侧聚合规则不同；
- 多变体算子不能直接相减；
- AICPU kernel 时长不能直接代表通信量；
- P 的 forward 之间存在 Free，Stage 不能直接当 TTFT。

## 5. 最终性能表模板

| 指标 | Baseline | Optimized | 变化 | 口径 |
|---|---:|---:|---:|---|
| TTFT P50 | | | | 客户端 |
| Prefill fw | | | | 同一输入 / fw |
| FIA/GBSA | | | | 实际 kernel |
| QSA Cube | | | | 同一 shape 变体 |
| LightningIndexerV2 | | | | 每 fw |
| QSA Prolog | | | | 每 fw |
| QSA compress | | | | 每 fw |
| HCCL/AICPU | | | | 分段 |
| Cube/Vector/MTE2 | | | | profile |
| 吞吐 | | | | 同并发 |

## 6. 结论等级

- **已证实收益**：同口径 A/B、精度通过、端到端方向一致；
- **算子级收益**：单算子变快，但端到端未传导；
- **方向性收益**：版本或 profile 口径不完全一致，只能说明趋势；
- **未归因**：差异没有源码、shape、调用次数或版本证据；
- **回归**：精度、TTFT、Prefill wall-clock 或稳定性下降。
