# Prefill MTP：cache-only 与异步首 token

## 优化原理

P 侧不需要产生 draft token，只需要为 D 侧 proposal 建立 MTP 层的 prefix
KV。`prefill_cache_only` 只执行融合输入、GR mix、QKV projection、K-Norm、
RoPE 和 KV 写入，跳过 attention、O projection、MLP、logits 和 sampling。
随后把该 draft KV 作为独立 cache group 传给 D。

Async 版本再把 cache-only 放到独立 NPU stream，P 先返回首 token，下一次
`execute_model` 开头用 event 保护 drafter buffer。

## 适用条件

- P 是纯 KV producer，通常 `DP=1、PP=1、DCP=1`；
- D 必须同时启用同一 MTP method、权重、KV spec；
- P 的 drafter `enforce_eager=true`；
- async 仅适用于 `pd_prefill_worker` + `_prefill_mtp_cache_only`；
- 需要验证 RDMA 读取不会早于 P 的 KV 写完成。

## 实现位置与关键代码

- `llm_base_proposer.py:1718-1737`：prompt 全量 hidden 写 draft KV；
- `models/qwen4_exp/mtp.py:80-99`、`qsa.py:1410`：cache-only 上半段；
- `core/kv_cache_placement.py:119-139`：`_kvpp_is_draft`；
- `mooncake_connector.py:1393/2545`：MTP layer id；
- `model_runner_v1.py`：`_async_mtp_event`、`_async_mtp_stream`。

```python
is_async_prefill_mtp = (
    ascend_envs.ENABLE_ASYNC_PREFILL_MTP
    and self._is_pd_prefill_worker()
    and self.drafter is not None
    and getattr(self.drafter, "_prefill_mtp_cache_only", False)
)
```

## 性能证据

Worklog 记录 P 侧没有 draft sampling/rejection/额外 attention，仅多一次
QSA cache store，间接证明 cache-only 生效。async 的收益必须通过 TTFT A/B
确认；Worklog 明确指出它依赖 scheduler 延迟覆盖写完成，尚无显式 RDMA event。

## 回退与风险

P/D 一侧开关不一致会浪费传输，或使 D 读到未初始化 draft KV，造成 acceptance
接近 0 的静默退化。不能确认时序时回退同步 prefill。
