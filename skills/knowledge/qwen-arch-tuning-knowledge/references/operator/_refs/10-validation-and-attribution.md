# 稳定性验证、性能口径与收益归因

## 方法标识

- `PRIMARY_METHOD`: `VALIDATION_AND_ATTRIBUTION`
- Worklog：§1.1–§1.4.6、§5、§6、§E

## 优化原理

通过固定实验合同、分层 golden、统一 profile 聚合和明确的归因等级，把“实现生效”
与“性能收益”分开。任何版本差异先判断口径是否可比，再决定能否计算 delta。

## 适用条件

- 新增/替换 Ascend C、Triton、ACLNN 或融合算子；
- 1118 `rows3` 与 1125 `op_statistic` 这类多版本比较；
- 同时有 client、step trace、kernel 和 HCCL/AICPU 数据；
- 需要输出可审计的性能与稳定性报告。

## 实现位置

- `kernel_details.csv`
- `op_statistic.csv`
- `step_trace`
- `qwen38_forward_optimization.html`
- Worklog §5 中的 `_analysis/q38_1125/{agg,cmp,comm,modules,blk,shapes}.py`

## 关键代码/口径

```text
P: 4 prefill forward，按 /fw
P: compute / AICPU shell / hcom / AivKernel 分开
D: 至少 33 step
D wall-clock: 相邻 sample_recovered_tokens_kernel 间隔中位数
operator: 同一 (name, shape, dtype) 聚合规则
client: TTFT p50/avg、TPOT、吞吐
```

三层证据：

```text
源码机制 + kernel/调用次数 + 同口径 A/B
```

Worklog 已明确的口径陷阱：

- 1118 `rows3` 每个 kernel name 只保留最大变体并过滤低调用项；
- 1125 `op_statistic` 使用全变体合计；
- `MatmulReduceScatterV2`、`MatMulV2`、`Slice` 等不能直接相减；
- AICPU kernel 时间被 host 调度放大，不能直接等价为通信量。

## 性能/稳定性证据

- 1118→1125 D 步墙钟 `28.6→22.05 ms`（`−22.9%`），与客户端 TPOT
  `11.98→9 ms` 方向一致；这是可作为系统级证据的 wall-clock 对齐。
- 同一轮 D 计算量略升但重叠度 `1.12×→1.30×`，说明只看 kernel 累计会误判。
- 未归因 6 项约 `−42.7 ms/fw`，Worklog 明确要求在 clean build/micro-bench/
  报文 shape 核实前不计入收益。

## 验证与回退

性能报告至少包含：

| 类别 | 必须输出 |
|---|---|
| correctness | golden、误差、输出 token、acceptance |
| stability | crash/hang/OOM、graph hit、fallback/retry、方差 |
| operator | name、shape、calls、stream、latency |
| system | P/D wall-clock、overlap、TTFT/TPOT/吞吐 |
| attribution | commit、开关、源码机制、证据等级 |

若 candidate 只改善 kernel 累计而不改善 wall-clock，结论写“局部改善，无端到端收益”；
若客户端改善但 profile 不改善，检查上下文、并发和测量窗口，不自动归因给代码。
