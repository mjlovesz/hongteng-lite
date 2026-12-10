# Shared Expert 多流与 Dispatch 窗口重叠

## 1. 优化原理

Routed experts 依赖 EP 通信；shared expert 不依赖 routed token dispatch，
二者可以使用不同资源并行。把 shared expert 从主流移到独立 stream，并在
dispatch 的通信窗口提前发射，使 HBM/Vector 工作覆盖通信空档。

1125 的 `SHARED_EXPERT_DISPATCH_OVERLAP` 进一步取消 shared expert 对
`routed_gmm2_start`/`routed_combine_start` milestone 的过度等待。

## 2. 适用条件

- `multistream_overlap_shared_expert` 已开启；
- shared expert 的输入布局与当前 P/D 形态匹配；
- P 侧 AGRS 使用 replicated shared expert；
- shared expert 和 EP 通信不存在 stream/event 死锁；
- Decode 侧小 batch 不能假设 Prefill 的复制方式。

P 侧通常复制 shared expert 权重并消费 SP shard；D 侧通常仍是 TP 切分、全量
4 行输入，两者不能复用同一 shape 假设。

## 3. 实现位置

- `model.py`、`hc_sp.py`、`shared_experts.py`；
- `ops/fused_moe/shared_experts.py`；
- 环境变量：`multistream_overlap_shared_expert`、
  `VLLM_ASCEND_SHARED_EXPERT_DISPATCH_OVERLAP`。

相关 commit：`344d131b8`、`c28b3b6bf`。

## 4. 关键代码

```python
# shared_experts.py（概念结构）
if dispatch_window_overlap:
    # 不等待 routed milestones，紧跟 gate_up 在 shared stream 发射
    activation = gate_up(...)
    down = down_proj(activation)
    gated = gate(down)
else:
    wait_for_routed_stage(...)
    ...
```

AGRS 路径的硬前提：

```python
assert self.replicate_shared_expert and self.shared_expert is not None
```

输入 all-gather 必须留在默认流；Worklog 明确指出把它与默认流 EP 集合通信
同时放到 auxiliary stream 可能死锁。

## 5. 性能证据

- 1112→1114：shared expert 从约 21.1 ms 主流串行工作变为约 9.5 ms
  busy time，落在独立 stream；MoE 合计约 `92.3→69.1 ms`。
- `c28b3b6bf` 自测 TPOT `24.268→23.619 ms`，约 `-2.7%`。
- 1125 中 shared expert down 仍有约 4.4 ms/step 串行工作，说明该方法主要
  是隐藏延迟，不是降低 GEMV 本身成本。

## 6. 回退和验证

验证 stream timeline、event 顺序、死锁、shared+routed 输出。若没有足够的
通信窗口、shared expert 已经在关键路径之外，或出现跨 rank 等待，则关闭窗口
重叠，保留独立流或原主流路径。
