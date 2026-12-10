# PD KV 传输与异构 TP 布局适配

## 优化原理

P 和 D 使用不同 TP 时，KV cache 的 page/block、Q head 映射、Mamba state 和 Mooncake block 配对不能再假设同构。该方法不改变生产端 KV 格式，而在消费端修正：

1. P/D 的 `pd_tp_ratio` 和 head 映射；
2. QSA packed cache 的 singleton stride；
3. Mooncake 对 QSA cache 与 Mamba state 的 transpose 规则；
4. prefix-cache 命中后的 token-range block 配对。

这首先是正确性方法，其次才是性能方法。错误表现包括乱码、输出截断、偶发挂起和读到其它请求的 KV。

## 适用条件

- P TP8、D TP4 等异构 TP；
- Qwen3.8 的 24 Q heads、2 KV heads；
- P/D 共享 KV 传输，但 page size 由 D 侧约束；
- D 侧存在 prefix-cache 命中；
- cache spec 同时包含 QSA 和 Mamba/GDN state。

Worklog 中的示例：D 侧 Q head 为 6、每页 `6×256=1536` token；P 侧 Q head 为 3，但 P 仍须接受 1536 block，而不能把它误算为 768。

## 实现位置

- `qsa_cube_attention_tiling.cpp`、QSA adapter/tiling；
- `models/qwen4_exp/qsa.py`；
- `distributed/kv_transfer/kv_p2p/mooncake_connector.py`；
- PD block 配对和 prefix-cache 路由。

相关 commit：`1ac165b78`、`b307e1469`、`f10bba726`。

## 关键代码

```python
# 消费端保留原 page layout，只规范 singleton stride。
if not isinstance(kv_cache, tuple):
    ck = kv_cache[..., : self.head_size]
    cv = (kv_cache[..., self.head_size:self.head_size * 2]
          if kv_cache.shape[-1] >= self.head_size * 2 else ck)
    ck = canonicalize_singleton_dim_strides(ck)
    cv = canonicalize_singleton_dim_strides(cv)
```

```python
# QSA cache 与 Qwen3.8 wire-v2 Mamba state 不使用 GQA transpose。
if group_spec.get("kv_cache_spec_type") == "AscendSFAIndexerCacheSpec":
    return True
if group_spec.get("qwen38_wire_version") and group_spec.get("qwen38_state"):
    return True
return False
```

prefix-cache 命中时，按 `num_computed_tokens` 偏移每个本地 block 的 token 区间，配对 D 的 kernel block 与真正持有对应 token 的 P block；不能再简单从两个列表各丢前 `m` 个 block。

## 性能证据

该项的直接证据是精度和稳定性修复，不应虚构为时延收益。Worklog 明确指出：症状是精度异常和偶发打挂，不是性能问题。

## 验证要求

- 冷请求、完整 prefix-cache 命中、部分命中；
- P TP8/D TP4、同构 TP；
- QSA page 768/1536/384；
- Mamba state 与 QSA cache 混合传输；
- 检查最后一个 block 是否截断；
- 对比 cache byte offset、layer id、block id 和 token range。
