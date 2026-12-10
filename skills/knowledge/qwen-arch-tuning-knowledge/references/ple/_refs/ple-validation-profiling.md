# PLE Validation and Profiling

## 1. Baseline 采集

固定模型、镜像、输入、并发、图像尺寸、TP/ETP、seed 和开关。每个版本至少：

1. smoke test；
2. warmup 后重复两轮以上；
3. 保存原始 profile 和启动命令；
4. 用同一 `/forward`、`/request` 或 `/image` 口径汇总。

## 2. 必采指标

### PLE

- `CloudLookupPleEmbedding`、fallback lookup 的次数/stream/时延；
- `_ple_hash`、`CloudPleShortConv`、`CloudPleGate`；
- ETP all-reduce；
- lookup 到 consumer 的等待时间；
- output copy 或中间张量字节量。

### 资源与调度

- device HBM、pinned host 内存、UVA/H2D；
- stream 39/主流的 overlap；
- event wait、Free、Communication(Not Overlapped)；
- CPU preprocess、ZMQ/IPC、队列等待；
- graph/eager 和 fallback 命中。

### 用户级

- PLE 开关前后 TTFT P50/平均/P99；
- 多模态 TTFT、TPOT、吞吐；
- image token 数、请求 CPU 时间；
- 视觉任务质量和输出误差。

## 3. 计算规则

```text
lookup_visible = lookup_duration - overlap_hidden
end_to_end_gain = (baseline - candidate) / baseline
```

不要用 kernel 累计直接替代 TTFT；不要把客户端收益全部归因给 PLE，除非
调用次数、stream、输入和其他变更均已固定。

## 4. 精度矩阵

| 路径 | 必测 |
|---|---|
| lookup | 边界 id、重复 id、跨 rank owner、空 active rows |
| prefetch | stream 顺序、buffer 复用、并发请求、ETP reduce |
| direct-write | 非 contiguous output、尾部 rows、fallback |
| conv/gate | BF16、固定 kernel size、不同 token 数 |
| 图像 | RGB/非 RGB、尺寸边界、超尺寸、缺库、错误回退 |
| 稀疏化 | 稀疏比例、视觉质量、长短 prompt |
| sidecar | timeout、进程退出、协议版本和回退 |

## 5. 性能证据模板

```text
版本/commit：
硬件与并行：
输入与开关：
baseline：
candidate：
PLE kernel：
stream overlap：
HBM/pinned host：
TTFT/吞吐：
精度：
可归因收益：
未归因项：
```
