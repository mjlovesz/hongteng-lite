# QSA Prefill Tiling、Page Layout、KV Cache 与 Metadata

## 1. 优化原理

QSA Prefill 的实际性能高度依赖 query head 映射、page size、KV cache
布局、block-table stride 和 tiling key。布局不匹配会导致额外 rebuild、
copy、fill 或错误的 gather 粒度，即使核心 Cube kernel 没变也会拖慢
Prefill。

## 2. Worklog 方法

### 2.1 PD TP 异构适配

- commit：`1ac165b78` / `b307e1469` / `f10bba726`；
- 位置：`qsa_cube_attention_tiling.cpp`、`mooncake_connector.py`、
  `qsa.py`；
- 方法：按 `pd_tp_ratio` 重算 head 映射；修复 MLA/Mamba block 配对；
  D 侧 prefix-cache 命中时重新配对异构 GCD block；
- 适用：P/D TP 不同或 PD 异构部署。

### 2.2 QSA page 和 cache

Worklog #29：

- 支持 `page_size=128/384`；
- 移除 key_cache rebuild；
- bridge.cpp 重构；
- 移除 replica 全设备同步屏障。

Worklog #47/#48：

- 细粒度 APC；
- QSA 支持 384-token page，与 pad factor 对齐。

### 2.3 Metadata

Worklog #38：

- `qsa_patch.py`；
- 按真实请求数裁剪；
- 缓存 producer 谓词和 block-table strides。

## 3. 适用条件

- profile 出现 key cache rebuild、额外 copy、fill、metadata kernel 或同步；
- page size 与 KV layout 不匹配；
- PD TP 异构或 prefix cache 命中；
- QSA Cube / Indexer 的输入地址准备占比较高。

不适用：

- 没有证明布局准备是主瓶颈；
- 直接改变 page / block-table 协议而没有端到端精度测试；
- 只优化 metadata 却忽略 QSA kernel 本身占比。

## 4. 关键代码与检索锚点

```text
qsa_cube_attention_tiling.cpp
csrc/attention/qsa_cube_attention/bridge.cpp
qsa.py
qsa_patch.py
mooncake_connector.py
six_region_kv_cache_layout.py
```

重点搜索：

- `pd_tp_ratio`；
- `page_size`；
- key cache rebuild；
- replica sync / device barrier；
- block-table stride；
- producer predicate；
- `KV_CACHE_PAD_FACTOR`；
- tiling key 和 head 映射。

## 5. 性能证据

Worklog 的直接证据：

- QSA Cube 1125 仍为 `43.28 ms/fw`；
- QSA 相关调用 1125 为 `12 次/fw`；
- page / APC 方法的独立收益没有在 Worklog 中单独隔离；
- 因此实施本方法时必须做 layout micro-benchmark 和端到端 A/B，
  不能将 QSA Cube 的 −12.2% 全部归因于 page/layout。

## 6. 回退路径

- page size 不支持时回退 128 或原始 page；
- PD TP 不匹配时使用原 head 映射；
- metadata cache 失效时重建；
- 关闭新 bridge / layout 开关后保留原同步和 rebuild 路径。

## 7. 验收重点

- block-table 非连续和跨 page；
- page size 128/384；
- prefix cache 命中 / 未命中；
- PD TP 异构；
- 长序列；
- Q/K/V gather 地址和输出逐元素一致。
