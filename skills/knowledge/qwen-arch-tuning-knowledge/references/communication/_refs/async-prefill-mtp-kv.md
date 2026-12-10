# Async Prefill MTP 与 Draft KV 传输

## 优化原理

Prefill 节点的 MTP 在 cache-only 场景只需为 D 建立 draft 层的 K/V，不需要产生 draft token。把 MTP cache-only 放到独立 NPU stream，并让 P 先返回首 token，可将 MTP KV 建立时间隐藏在后续调度和 D 启动延迟中。

MTP draft KV 与 target KV 是两套独立缓存；P 建立的全量 prompt draft KV 必须参与 PD 传输，D 的 drafter 才能在第一个 decode step attend 整个 prompt。

## 适用条件

- P 是纯 producer，D 是 consumer；
- `prefill_cache_only` 能只做 QKV projection、K-Norm、RoPE 和 cache write；
- P/D 使用相同 draft 权重、layer id 和 KV cache spec；
- P：`enforce_eager=true`，D：graph/full decode；
- PP=1、DCP=1、DP=1，且模型满足代码断言。

P/D 的 MTP 开关必须同时开启。P 开 D 关会白建/白传 cache；P 关 D 开会读未初始化 cache 或在首个 decode step 重建。

## 实现位置

- `worker/model_runner_v1.py`；
- `llm_base_proposer.py`；
- `models/qwen4_exp/mtp.py`、`qsa.py`；
- `distributed/kv_transfer/kv_p2p/mooncake_connector.py`。

相关 commit：`aa4a6e1c4`，并与 `f08cd2719` 的 prefill skip/cache-only 路径配合。

## 关键代码

```python
is_async_prefill_mtp = (
    ascend_envs.ENABLE_ASYNC_PREFILL_MTP
    and self._is_pd_prefill_worker()
    and self.drafter is not None
    and getattr(self.drafter, "_prefill_mtp_cache_only", False)
)
```

执行约束：

```text
P: prefill_cache_only -> 写全量 prompt 的 draft KV -> 返回空 draft
D: 读取独立 draft KV -> proposal
下一次 execute_model 开头 wait event，保护 drafter buffer
```

## 性能证据

Worklog 没有给出独立 async-only 数字，但明确指出同步 MTP 会把首 token 延后；cache-only 的 1114 间接证据是 P 侧无 draft sampling/rejection kernel，仅多一次 QSA cache store。

## 风险和验证

- 当前路径依赖 scheduler 路由和 decode 启动延迟覆盖 NPU 写完成时间，没有显式 RDMA completion event；
- 高并发、低延迟场景必须验证 D 不会过早读取未写完的 draft KV；
- 验证 P/D 同步、cache byte 对齐、MTP acceptance、首 token 和第一步 decode 精度；
- event 未完成时必须保留同步回退。
