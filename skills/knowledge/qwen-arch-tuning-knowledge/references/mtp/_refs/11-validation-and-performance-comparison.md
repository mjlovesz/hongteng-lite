# MTP 精度验证与性能对比

## 优化原理

MTP 优化的验收不是单一延迟数字，而是“输出正确 + draft KV 正确 +
acceptance 不退化 + 步墙钟改善”的联合门禁。每轮只比较一个
`PRIMARY_METHOD`，必要的依赖开关只作为该方法的组成部分。

## 适用条件

- 已冻结 baseline commit 和运行环境；
- baseline/optimized 使用同一输入、seed、warmup、正式次数；
- 先完成 correctness，再采集性能。

## 实现位置与关键代码

验证入口应覆盖：

- `models/qwen4_exp/mtp.py`、`qsa.py`：KV/QKV；
- `llm_base_proposer.py`：proposal/graph；
- `spec_decode_utils.py`：accepted token；
- `model_runner_v1.py`：stream/D2H；
- 对应 Triton/Ascend C 单算子测试。

## 必测矩阵

```text
P: prompt 短/长、cache-only、one-step、P/D KV 传输
D: batch=1/多、K=1/3、capture bucket 边界、prefix cache
采样: greedy、probabilistic、不同 top-k/top-p
图: eager、FULL、必要时 PIECEWISE
状态: 新请求加入、请求结束、padding、并发
```

## 性能证据

报告以下项目，并给出原始路径：

| 指标 | baseline | optimized | 证据 |
|---|---:|---:|---|
| P MTP 工作量 | | | kernel/step trace |
| D step wall-clock | | | sample interval |
| TPOT/TTFT | | | client benchmark |
| acceptance | | | accepted/proposed |
| draft kernel calls | | | op statistic |
| D2H/event | | | timeline |

历史参考值：小核融合 −9% stream564、draft metadata −0.468 ms/step、
采样融合 0.18 ms/step。它们不是新环境承诺。

## 回退与风险

任何 acceptance、输出序列、KV layout 或 P/D layer id 异常都阻断性能结论。
若只有 kernel 累计下降而 step wall-clock/TPOT 不变，结论为“无端到端收益”，
回到瓶颈定位。
