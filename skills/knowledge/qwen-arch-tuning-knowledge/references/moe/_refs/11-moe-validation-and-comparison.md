# MoE 验证、指标口径与收益归因

## 1. 优化原理

MoE 优化的收益可能来自：

1. 少算；
2. 少通信；
3. 少 launch/同步；
4. 多流重叠；
5. 仅仅是构建刷新了旧 kernel。

报告必须区分这五类，不得将 kernel 累计下降自动等同于端到端收益。

## 2. 适用条件

所有 MoE A/B、版本回归、开关验证和历史 profile 对比。

## 3. 实现位置

- Worklog 复采脚本：`_analysis/q38_1125/agg.py`、
  `cmp.py`、`comm.py`、`modules.py`；
- 原始数据：`kernel_details.csv`、`op_statistic.csv`、`step_trace`；
- 运行入口和开关记录：`scripts/{p,d}.sh`、`envs.py`；
- 业务指标：TTFT、TPOT、吞吐、acceptance。

## 4. 关键代码与比较规则

### Prefill

优先报告：

```text
计算 /fw
AICPU 通信壳 /fw
HCCL hcom /fw
AIV /fw
Communication(Not Overlapped)
```

### Decode

优先报告：

```text
计算 /step
通信+壳 /step
kernel 累计 /step
步墙钟 /step
overlap = kernel 累计 / 步墙钟
```

步墙钟使用相邻 `sample_recovered_tokens_kernel` 间隔中位数；不能用总时间除以
步数替代，除非采集窗口和边界完全一致。

### 归因规则

- 同一 kernel、同一 shape、同一聚合规则才可做精确 delta；
- 1118 `rows3` 只保留最大变体，1125 `op_statistic` 是全变体合计，跨两者只
  判断方向；
- 共享专家 hidden work 下降可能只是被流重叠隐藏；
- `CloudMoeFusion` 需要同时观察调用链消失、融合 kernel、新步墙钟；
- `MoeGatingTopK` 必须同时报告输入行数，才能证明是分片而非偶然变快。

## 5. 性能证据模板

```markdown
### Attribution
- reduced work:
- reduced communication:
- hidden by overlap:
- changed launch count:
- unverified/build-related:

### Evidence
- kernel names/counts:
- stream timeline:
- shape/dtype:
- step wall clock:
- client TTFT/TPOT:
```

## 6. 回退和验收

精度失败、acceptance 下降、步墙钟无改善、只在单一噪声样本中改善、或无法
复现实验时，不接受优化。将方法退回 `DEFERRED_METHODS`，补采证据后再选择。
