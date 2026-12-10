# QSA Prolog, KV Layout and PD TP Contract

## 优化原理

本组包含两类 Decode 相关边界优化：

1. `CloudQsaProlog` 将 QKV、Norm、RoPE 等前处理合并，减少 BF16 往返和 launch；
2. PD TP 异构时在消费端保持原始 packed KV page layout，规范 singleton stride，
   并避免 Mooncake 对 Mamba state 做错误 GQA transpose。

## 适用条件

- Prolog：QSA QKV/norm/RoPE 的 shape、dtype、head 合同满足 cloud op；
- layout：P TP8、D TP4，Qwen3.8 2 KV head、Q head/卡为 3/6；
- page size、block size 是 kernel 支持的 256 倍并满足 `>= num_heads*256`。

## 实现位置与关键代码

- Prolog：`qsa.py`、`main_prolog.py`，commits `530030cf2`、`3ad3ef8c5`、
  `547c17d09`；
- layout：`models/qwen4_exp/qsa.py`、`qsa_cube_attention_tiling.cpp`、
  `distributed/kv_transfer/kv_p2p/mooncake_connector.py`；
- QSA kernel：`csrc/attention/qsa_cube_attention/`，移除 replica 全设备同步、
  支持 page 128/384 的 commits `c7659b9cf`、`d92218705`、`3c84fde01`、
  `1c4ee6345`。

```python
# 消费端直接取原始 page layout，避免无意义 transpose
ck = kv_cache[..., :head_size]
cv = kv_cache[..., head_size:2 * head_size]
ck = canonicalize_singleton_dim_strides(ck)
cv = canonicalize_singleton_dim_strides(cv)
```

## 性能与证据

1125 `CloudQsaProlog` 为 2.58 ms/fw、12 次；Worklog 未给出独立 Decode
Prolog 收益，应以当前 profile 重新归因。异构 layout 的主要证据是精度异常、
偶发打挂和 block 配对错误，不应当伪装成性能收益。

## 风险与验证

必须验证 TP4/TP8、cold/prefix cache、Mamba state、page 128/384、stride、
KV 传输长度及 P/D block 配对。
