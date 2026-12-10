# KV Cache 粒度与跨 NPU 传输契约

## 优化原理

PD KV 传输的最小复用/传输单元由 scheduler block、QSA page、Mamba/SSM page 和 cache region 共同决定。TP 越小，SSM page 可能越大，造成：

- P/D 远端 block size 不一致；
- prefix-cache 复用粒度过粗；
- K 页和 SSM 页共享 backing 时出现地址别名；
- QSA kernel 因 page size 不满足 tile 约束而回退或失败。

细粒度 APC 通过 `VLLM_ASCEND_KV_CACHE_PAD_FACTOR` 缩小 scheduler block，并在 K/SSM page 不同大小时拆独立 region。它减少传输和复用的无效尾部，但会增加 block 数、元数据和调度开销。

## 适用条件

- P/D 使用不同 TP；
- prefix-cache 命中率受 block 粒度限制；
- K page 与 SSM page 的字节大小不同；
- QSA kernel 支持目标 page size（Worklog 记录 384-token page 支持）；
- 能同步更新 P/D 的 cache spec、region、block id 和传输握手。

这不是只改一个环境变量的优化。block size、page size、region 和 QSA tiling 必须一起验证。

## 实现位置

- `six_region_kv_cache_layout.py`；
- `patch_mamba_config.py`；
- `model_runner_v1.py`；
- QSA tiling/adapter；
- `distributed/kv_transfer/kv_p2p/mooncake_connector.py`。

相关 commit：`1c4ee6345`。

## 关键代码

```python
kv_cache_pad_factor = max(1, envs_ascend.VLLM_ASCEND_KV_CACHE_PAD_FACTOR)
aligned_k_token_bytes = k_token_bytes * kv_cache_pad_factor
if max_ssm_bytes % aligned_k_token_bytes:
    raise ValueError(...)
aligned_block_size = max_ssm_bytes // aligned_k_token_bytes
```

```python
separate_k_region = k_page_bytes != ssm_page_bytes
qsa_main_region = "r2"
if separate_k_region:
    page_sizes = (*page_sizes, k_page_bytes)
    qsa_main_region = "r7"
```

## 性能证据

Worklog 给出的粒度示例：

| 模型 | TP8 | TP4 | TP2 |
|---|---:|---:|---:|
| Qwen3.8-Flash-Next fp32 SSM | 768 | 1536 | 3072 |

`pad_factor=2` 可将示例 block 缩为 384/768；收益应通过 prefix-cache 命中率、实际传输 bytes、元数据开销和 TTFT A/B 验证。Worklog 未给出独立的端到端收益数字。

## 风险与验证

- 缩小 block 后 block 数和 metadata 增加；
- K/SSM region 不拆分会产生 block id 地址别名；
- P/D 传输粒度必须一致，且 QSA page 必须是 tile 的整数倍；
- 需要覆盖冷请求、完整命中、部分命中、尾页和 Mamba state；
- 如果只是修复 block mismatch，不要把结果记为性能收益。
