# MTP 分析、基线和 profiling

## 优化原理

提前预测后续 Token 的收益来自三类来源：少做 P 侧无用工作、隐藏 D 侧
metadata/host 同步、降低 draft proposal 的通信和 launch。必须先把它们与
target forward、通信和接受率分开，否则会把综合收益误归因给 MTP。

## 适用条件

所有 MTP 优化前置使用；没有统一代码、镜像、workload 和 profile 口径时，
只做分析，不实现。

## 实现位置与关键代码

- `model_runner_v1.py`、`llm_base_proposer.py`；
- `spec_decode_utils.py`；
- `compilation/breakable_aclgraph.py`；
- profile 文件：`kernel_details.csv`、`op_statistic.csv`、`step_trace`。

## 关键测量

```text
decode_step_wall_clock =
  median(t(sample_recovered_tokens_kernel[i+1])
       - t(sample_recovered_tokens_kernel[i]))
acceptance = accepted_tokens / proposed_tokens
```

同时记录 draft K、proposal/rejection 次数、stream、event、D2H/H2D、graph
命中和实际环境变量。1118/1125 的 profile 说明新增 kernel 名称和调用次数是
判断开关是否生效的必要证据。

## 性能证据

Worklog 的 1118→1125 Decode 步墙钟 `28.6→22.05 ms` 与客户端 TPOT
`11.98→9 ms` 同方向，但包含 CloudMoeFusion、GDN/QSA 等多项改动；不能作为
任一 MTP 方法的单独收益。

## 回退与风险

旧 rows 只保留最大变体、 新 op_statistic 全变体合计时，禁止精确 delta。
profile 出现但脚本未导出的开关要记录为部署差异，并在复现前补齐脚本。
