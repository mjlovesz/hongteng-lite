# QSA Decode Validation and Comparison

## 单算子

固定同一输入，对 attention、store、metadata、gate 和 direct metadata 分别比较：

- BF16 输出逐元素 max abs/max rel/MSE；
- bounds、slot、block table、cache rows；
- 合法/非法 head、page、query span；
- fallback 与优化路径；
- 重复运行确定性、NaN/Inf。

## 模型端到端

至少覆盖：

- TP4 Decode，batch 1 和多请求；
- MTP K=3，target/draft；
- FULL graph replay 多轮；
- prefix cache 命中和冷请求；
- P TP8 → D TP4 的 PD KV transfer；
- thinking/non-thinking（若服务路径不同）。

记录 MTP acceptance、生成 token、首个 decode step 尾延迟和 graph miss。

## 性能对比

采用固定的 warmup、正式 step 数和 seed。主表必须同时给出：

| 层级 | 指标 |
|---|---|
| 服务 | TPOT、吞吐、P50/P99 |
| 墙钟 | `sample_recovered_tokens_kernel` 间隔中位数 |
| kernel | QSA attention/store/metadata/gate 时延和次数 |
| 资源 | MTE2/Vector/Cube、HBM/L2、block |
| 调度 | overlap、Free、Communication(Not Overlapped)、graph hit |

1125 的参考口径是：计算 26.10 ms/step、kernel 累计 28.59 ms/step、
step wall-clock 22.05 ms、重叠度 1.30×。若优化后 kernel 累计下降但
step wall-clock 不降，不能宣称 Decode 性能收益。

## 归因规则

1. 单轮只改变一个主优化方法；
2. 新增/消失 kernel 必须与源码 commit 和环境开关对应；
3. 多变体算子必须使用相同聚合规则；
4. 未归因的 HCCL/AICPU 或构建缓存变化单独列出；
5. 只报告已验证的收益，commit 自测与实际 profile 分开标记。
