# PLE Method Selection

## 1. 决策表

| 观测瓶颈 | 主方法 | 不选其他方法的理由 |
|---|---|---|
| PLE 表占 HBM，lookup 在主流暴露 | offload + UVA prefetch | 先消除容量和结构性等待，不能先调 conv |
| lookup 已在侧流，但 output copy 明显 | gather 直写 | 改 kernel 写入方式，不能把 stream 重排当成同一方法 |
| hash 后有多次 conv/norm/gate 小 kernel | short-conv/gate fusion | launch 主导，tiling 或 offload 不直接减少 launch |
| CPU decode/resize/normalize 占 TTFT | OnePass Patch Fusion | 先减少内存遍历，sidecar 需在 CPU 争用证据充分时选择 |
| 图片 token 数放大 Prefill | token sparsification/idar | 这是有损算法路径，必须有质量余量 |
| IPC/请求进程阻塞明显 | sidecar | 代价是进程和协议；没有 CPU 争用证据不选 |
| ViT 小算子链占主导 | ViT fused op | 只在 profile 证明 launch 链为主因时开发 |

## 2. 单一主方法规则

输出格式必须是：

```text
主瓶颈：PLE lookup 在主流暴露，且 device 表挤占 KV cache
主方法：PLE offload + UVA 多流预取
配套方法：gather 直写（仅在独立 A/B 已证明后启用）
不选：short-conv/gate，当前 profile 占比不足
验证指标：lookup stream overlap、PLE wait、HBM、TTFT、精度
```

PLE prefetch 与 gather 直写在实现上正交：

- prefetch 决定 lookup 何时、在哪条 stream 执行；
- direct-write 决定 lookup 是否直接写调用方 output。

但一轮实验仍须指定唯一主方法，分别报告配套方法的边际贡献。

## 3. 负向判断

- 如果主流等待点不是 PLE lookup，不能选 prefetch；
- 如果 lookup 已是独立 stream 且无 copy，不能选 direct-write；
- 如果 `CloudPleShortConv`/`CloudPleGate` 已经一次/forward，不能只因低利用率
  继续融合；
- 如果图片稀疏化没有视觉质量预算，不能作为默认无损优化；
- 如果 profile 口径中 PLE kernel 与 CPU/客户端窗口不同，不能直接做收益归因。
