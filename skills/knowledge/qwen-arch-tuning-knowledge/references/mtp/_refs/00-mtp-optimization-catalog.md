# MTP 优化措施目录

来源：`qwen38_optimization_worklog.md` §2.2、§3.1.3、§3.2、§3.5、§4、
§5、§6，以及 1118/1125 profiling 记录。

| 方法 | Worklog | 阶段 | 主要作用 | 性能证据 | 详细说明 |
|---|---|---|---|---|---|
| Prefill cache-only | `aa4a6e1c4`、`f08cd2719`/`f1451b89d` | P | 只建 draft KV | P 侧无 draft sampling/attention | [01](01-prefill-cache-only-and-async.md) |
| Async prefill MTP | `aa4a6e1c4` | P/PD | 首 token 不等 draft | 需以 TTFT A/B 验证 | [01](01-prefill-cache-only-and-async.md) |
| Skip spec tokens | `f08cd2719`、`f1451b89d` | P | K clamp 到 1 或 0 | 间接由 kernel 结构确认 | [02](02-prefill-skip-spec-tokens.md) |
| MTP FULL graph | `6e635bde5` | D | proposal 图捕获 | 消除 Python 串行；需 A/B | [03](03-mtp-full-graph-and-padding.md) |
| Padding 清零 | `6e635bde5` | D | 防 graph 脏数据 | acceptance `2.07→1.37` 的负例 | [03](03-mtp-full-graph-and-padding.md) |
| Draft metadata 多流 | `8f3b069c7` | D | metadata 与 proposal 重叠 | −0.468 ms/step | [04](04-draft-metadata-multistream.md) |
| Local argmax | `15e015d22` | D | vocab 通信降为 `O(2*TP)` | 需要 greedy A/B | [05](05-local-argmax-reduction.md) |
| Drafter 小核融合 | `a6445fe01` | D | QKV/prep/argmax 合并 | stream564 −9%，kernel −34% | [06](06-drafter-small-kernel-fusion.md) |
| Zero bubble | `6e635bde5`、`f08cd2719` | D | 去掉 host seq_len 同步 | 1117 Stage −3% 相关证据 | [07](07-zero-bubble-and-accepted-d2h.md) |
| Accepted-token D2H overlap | `d8f4a5683` | D | D2H 与 bookkeeping 重叠 | 原阻塞实测 11.5 ms | [07](07-zero-bubble-and-accepted-d2h.md) |
| MTP 专用 HC kernel | `cdd2e65b1`、`c680edab9` | P/MTP step0 | 避免 HC fallback | 1114 P 出现融合路径 | [08](08-mtp-specialized-kernels.md) |
| GDN batched metadata | `f80167b8b` | D/MTP | 批量构建 metadata | 不再逐组小 kernel | [08](08-mtp-specialized-kernels.md) |
| Fused top-k/top-p sampling | `a641a2b53` | D | 3 kernel→1 kernel | 0.18 ms/step，2 次 | [09](09-sampling-and-acceptance.md) |
| Acceptance profiling | 无 commit | D | 识别预测收益上限 | `sample_recovered_tokens_kernel` 等 | [09](09-sampling-and-acceptance.md) |
