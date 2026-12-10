# GDN 通信边界与流重叠

## 优化原理

GDN out_proj、HC-SP、MoE 之间存在相邻集合通信。把 GDN out_proj 的 MM+RS、HC 边界的 AGMM/RS 以及独立 shared-expert 流组织在通信窗口中，可隐藏通信和减少关键路径暴露；这不是 GDN kernel 内部数学优化，而是 GDN 的边界调度优化。

## 适用条件

- TP/SP/HC-SP 形态明确；
- 通信与计算资源正交；
- stream/event 顺序已证明无死锁；
- shared expert 是 replicated 形态时才能吃 pre-gather SP shard。

## 实现位置

```text
hc_sp.py
model.py
shared_experts.py
fused_moe.py
gdn.py
```

相关方法：

- `HC_SP_TP_EDGE_FUSION`：AR → RS + AGMM。
- `HC_SP_GATHER_MM`：HC AG 融入 GDN 投影。
- `HC_SP_ROUTER_AGMM`：AG + router MatMul。
- `multistream_overlap_shared_expert`：shared expert 独立流。
- `VLLM_ASCEND_DECODE_SP`：decode SP on MC2。

## 关键代码与约束

```python
assert replicate_shared_expert and shared_expert is not None
# otherwise the pre-gather SP shard cannot feed replicated shared expert
```

融合 primitive 必须在启动阶段 probe；任一 rank 失败时 all-reduce 同步结果，全体回退，不能部分 rank 进入融合。

## 性能证据

1114：分片 router 使 `MoeGatingTopK` 15.95→3.02 ms；shared expert 独立流 busy time 21.1→9.5 ms；MoE 总量 92.3→69.1 ms。1125：GDN/边界的重叠度从 1.12× 提到 1.30×，D 步墙钟 28.6→22.05 ms。由于多个机制同时变化，GDN 边界收益必须用独立开关 A/B 拆分。
