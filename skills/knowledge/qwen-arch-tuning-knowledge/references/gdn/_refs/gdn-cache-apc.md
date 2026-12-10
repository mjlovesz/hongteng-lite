# GDN/SSM Cache、细粒度 APC 与 PD

## 优化原理

GDN 的 SSM state 与 attention KV cache 具有不同页粒度和复用语义。通过细粒度 APC 缩小 scheduler block，可减少 prefix-cache 的不可复用尾部；当 K 页和 SSM 页大小不同，拆分 region 可防止 view stride/offset 别名。

## 适用条件

- PD 或 prefix-cache 场景；
- SSM state 不允许按普通 attention KV 复用；
- TP 改变 page/block 粒度；
- QSA/GDN kernel 支持缩小后的合法 tile（Worklog 特别验证 384-token page）。

## 实现位置

```text
six_region_kv_cache_layout.py
patch_mamba_config.py
model_runner_v1.py
QSA/GDN cache spec 与 tiling
```

关键开关：`VLLM_ASCEND_KV_CACHE_PAD_FACTOR`。K/SSM 不等大时必须使用独立 region，不能让 K block id 别名到 SSM block 字节。

## 关键代码逻辑

```python
block = base_block // pad_factor
assert block % qsa_tile == 0
if k_page_size != ssm_page_size:
    allocate_independent_region("k")
    allocate_independent_region("ssm")
```

## 性能与正确性证据

Worklog 给出 Qwen3.8 fp32 SSM 的理论 block：TP8=768、TP4=1536、TP2=3072；pad factor=2 时分别缩小为 384、768、1536。该方法的主要收益是 cache 命中粒度，不应直接等同于 kernel 加速。

必须验证：

- prefix hit/miss、长 prompt、异构 P/D TP；
- Mamba state 不参与错误复用；
- P/D block size 与 Mooncake 配对；
- 并发请求不会读到其它请求的 SSM state。
