# QSA Prefill 通信内聚与 TP 边界融合

## 1. 优化原理

当 QSA Prefill 的计算本体不是最大瓶颈，而 AG/RS、AICPU 壳或 HCCL
通信在墙钟中暴露时，应减少通信轮次、将通信内聚到 dispatcher 或将
Matmul 与通信融合，提升通信和计算重叠。

Worklog 相关方法：

- AG/RS 内聚 dispatcher；
- HC 的 all-gather 延后给 MoE all-gather；
- 输出 reduce-scatter 回 shard；
- TP 边界 MatMul+RS（MMRS）；
- MoE 路由 AllGather+MatMul（AGMM）；
- MC2 作为背景方案，但当前分支与上游线性层实现存在差异。

## 2. 适用条件

- step trace 中 Communication(Not Overlapped) 暴露率高；
- AG/RS 次数多，且 QSA output projection 或邻接 TP 路径可融合；
- QSA kernel 本身没有明显低效；
- 能明确通信 tensor 的 shard、rank、stream 和同步契约。

不适用：

- 只看到 kernel 累计下降但墙钟没有下降；
- HCCL/AICPU 差异来自版本或报文尺寸，未完成隔离；
- QSA 是稀疏 gather 主导；
- 没有完成 T_comm / T_compute 隔离。

## 3. 实现位置

```text
token_dispatcher.py
hc_sp.py
gdn.py
fused_moe.py
ascend_forward_context.py
prepare_finalize.py
```

Worklog 关键 commit：

```text
344d131b8 / 770c83c5c
fcea74b4a
```

## 4. 关键代码与检索锚点

检查：

- `MoECommType=4` 的 dispatch/combine；
- AG、RS 的调用位置和次数；
- output projection 的 `matmul + reduce_scatter`；
- HC → MoE 边界；
- default stream 与独立 stream；
- HCCL 输入输出 shard；
- event / wait / record；
- QSA output 的 TP/SP layout。

## 5. 性能证据与口径

Worklog 1112：

- MC2 将 P kernel 从约 `696.5` 降到 `401.2 ms`；
- 但墙钟只下降约 `1.2%`；
- overlap 从 `1.58x` 降到 `0.92x`；
- 说明减少通信工作量不等于减少墙钟。

Worklog 1125：

- P 侧 AG/RS AICPU 壳下降很大，但被列为未归因；
- AG/RS 调用次数结构没有下降；
- 该收益不能直接归为通信融合。

因此本方法必须同时报告：

```text
T_compute
T_comm
Communication(Not Overlapped)
Overlapped
AG/RS/HCCL/AICPU 次数
Prefill wall-clock
```

## 6. 回退路径

- 保留 plain all_gather + matmul / matmul + reduce_scatter；
- communication fusion 失败时回退原 dispatcher；
- 对不支持的 TP/SP layout 关闭融合；
- 保留旧 stream 和同步路径。

## 7. 验收重点

- rank 间输出一致；
- TP4/TP8；
- stream deadlock；
- 通信异常和超时；
- 计算/通信重叠是否真实传导到 Prefill 墙钟；
- 不把 AICPU 调度时长当作通信量。
