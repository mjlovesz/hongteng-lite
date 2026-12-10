# 通信证据与测量规范

## 优化原理

通信优化必须同时观察“数据量、调用次数、暴露时间和墙钟”。单个 `hcom_*` 或 AICPU kernel 的耗时不是通信量的直接等价物：Host/AICPU 调度可能把 kernel 时长放大，而 HCCL 实际通信可能已经下降。

Worklog 的可靠口径：

- P：按 forward 平均，拆分计算、AICPU 通信壳、HCCL 和 AivKernel；
- D：按 step 平均，同时以 `sample_recovered_tokens_kernel` 间隔中位数作为步墙钟；
- 重叠度 = kernel 累计 / 步墙钟；
- 不同 profile 聚合规则不一致时，只判断方向，不做精确 delta。

## 适用条件

- 需要判断通信是否是当前关键路径；
- 需要在多个通信方法中选择唯一主方法；
- 需要解释“kernel 下降但 TTFT/TPOT 不变”；
- 需要识别 profile 与启动脚本不一致。

## 实现位置

- profiling：`kernel_details.csv`、`op_statistic.csv`、`step_trace`；
- Worklog 解析脚本：`_analysis/q38_1125/agg.py`、`cmp.py`、`comm.py`、`modules.py`、`blk.py`；
- 运行配置：`scripts/{p,d}.sh`、`envs.py`。

## 关键代码/命令

```bash
python _analysis/q38_1125/agg.py
python _analysis/q38_1125/cmp.py
python _analysis/q38_1125/comm.py
python _analysis/q38_1125/modules.py
```

```text
P: 计算 / AICPU 壳 / hcom / AivKernel
D: 计算 / 通信+壳 / kernel 累计 / step wall
```

## 性能证据

Worklog 1125：

- P 计算 276.5 ms/fw，AICPU 壳 28.7 ms/fw，HCCL 68.4 ms/fw；
- D kernel 累计 28.59 ms/step，步墙钟 22.05 ms/step，重叠度 1.30×；
- AG/RS 次数未减少时，不能仅凭 AICPU 壳变快声称通信结构优化；
- 1125 的 P 侧有 34% Free，P Stage 不能直接当 TTFT，TTFT 应以客户端为准。

## 判定规则

强证据：相同 shape/次数、同一口径 A/B、目标 kernel 变化和端到端墙钟同向。

中证据：目标 kernel/调用次数变化，但通信 group 或聚合口径不完整。

弱证据：仅有 commit message、未确认开关、或仅有 AICPU 时间变化。
