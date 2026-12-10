# P/D 异构 TP、KV cache 与 state layout 契约

## 方法标识

- `PRIMARY_METHOD`: `PD_KV_LAYOUT_CONTRACT`
- Worklog：#1、#2、#47/#48、§3.1.1、§3.4.1、附录 `383ea8268`、`51c44e6a7`

## 优化原理

在 producer/consumer 边界冻结 block/page、head、dtype、stride、layer id、offset、
state 排布和 transfer 粒度。P/D 可以使用不同 TP，但传输单位和消费端视图必须有明确
映射，不能依赖同构 TP 下“碰巧相等”的 stride 或 block。

Qwen3.8 例：P TP8 每卡 3 个 Q head，对应 768 page；D TP4 每卡 6 个 Q head，
对应 1536 page。P 侧必须使用 D 决定的 block size，且 Mamba state 不能被 GQA
transpose 破坏。

## 适用条件

- P/D TP 不同；
- QSA/GQA/Mamba/GDN 共用或分离 cache；
- prefix cache、MTP cache、APC 细粒度 page；
- 出现 shape/divisible、乱码、偶发错误或 cache 命中异常。

## 实现位置

- `models/qwen4_exp/qsa.py`
- `distributed/kv_transfer/kv_p2p/mooncake_connector.py`
- `six_region_kv_cache_layout.py`
- `patch_mamba_config.py`
- `patch_mamba_block_aligned_split.py`

## 关键代码/契约

```python
# consumer-side QSA: keep original packed page layout
ck = kv_cache[..., :head_size]
cv = kv_cache[..., head_size:head_size * 2]
ck = canonicalize_singleton_dim_strides(ck)
cv = canonicalize_singleton_dim_strides(cv)
```

```python
# do not transpose byte-contiguous Mamba state
if spec_type == "AscendSFAIndexerCacheSpec":
    skip_gqa_transpose = True
if wire_version and qwen38_state:
    skip_gqa_transpose = True
```

契约至少包含：

```text
producer/consumer TP
block_size/page_size
num_q_heads/num_kv_heads/head_dim
dtype and bytes per token
layer id and MTP layer id
token interval and num_computed_tokens
cache spec type and state layout
region/page aliasing rule
```

## 性能/稳定性证据

- Worklog §3.1.1：异构 TP 下错误会表现为精度异常和偶发打挂，不是普通性能回退。
- `VLLM_ASCEND_KV_CACHE_PAD_FACTOR` 可把 768/1536 等 block 缩小，但必须同时处理
  QSA tile 整数倍和 `r7` 独立 region，避免 K/SSM block 地址别名。
- `51c44e6a7` 修复 TP8 硬编码后支持运行期 head/page width；验收重点是 TP4 不越界、
  TP8 结果不回归。

## 验证与回退

冷请求、prefix 命中、部分命中、尾 block、P TP8/D TP4、MTP cache 和不同 page size
逐项比对。契约不一致时启动阶段拒绝或回退同构/原始路径，不能让错误 cache 进入 decode。
