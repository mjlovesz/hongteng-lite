# QSA Prefill Worklog 提取与边界

本文把 `qwen38_optimization_worklog.md` 中与 QSA Prefill 直接或间接相关
的优化项映射到可复用方法。编号沿用 Worklog 的“优化项”编号。

## 1. 直接相关方法

| Worklog # | 方法 | 关键 commit | 关键位置 | Prefill 相关性 |
|---:|---|---|---|---|
| 1 | PD TP 异构适配 | `1ac165b78` / `b307e1469` / `f10bba726` | `qsa_cube_attention_tiling.cpp`、`mooncake_connector.py`、`qsa.py` | 直接影响 QSA head 映射和 tiling |
| 6 | 零气泡异步调度 | `6e635bde5` / `f08cd2719` | `model_runner_v1.py`、`attention_v1.py` | 影响 Prefill/Decode 的同步暴露 |
| 8 | Prefill MTP skip spec tokens | `f08cd2719` / `f1451b89d` | `model_runner_v1.py`、`llm_base_proposer.py` | 直接是 Prefill 路径 |
| 13 | Mamba Prefill checkpoint | `334ac988f` | `patch_mamba_prefill_checkpoint.py` | 仅当目标模型同时走 Mamba Prefill |
| 17 | AG/RS 内聚 dispatcher | `344d131b8` / `770c83c5c` | `token_dispatcher.py`、`hc_sp.py` | 影响 QSA 后续 TP/SP 通信 |
| 18 | TP 边界 MMRS + AGMM | `fcea74b4a` | `hc_sp.py`、`gdn.py`、`fused_moe.py` | 影响 Prefill 通信边界，需 profile 确认 |
| 19 | Matmul + RS 融合 | `fcea74b4a` | `hc_sp.py`、`gdn.py` | 仅当 QSA output projection 走该路径 |
| 25 | HC token 打包 | `3f9e50451` | `hyperconnection.py`、`hc_new.py` | 非 QSA 本体，可能影响邻接 Prefill 链 |
| 26/27 | QSA Prolog 开发与接入 | `530030cf2` / `3ad3ef8c5` / `8e2c03f10` | `qsa.py`、`main_prolog.py` | 直接相关 |
| 29 | QSA 算子优化 | `c7659b9cf` / `d92218705` / `3c84fde01` / `1c4ee6345` | `csrc/attention/qsa_cube_attention/`、`qsa.py` | 直接相关 |
| 30/31 | LightningIndexerV2 TP4 与参数优化 | `933e3b054` / `4b63bbae6` / `e710bb2a6` | `lightning_indexer.py`、LI-v2 op、`qsa.py` | 直接相关 |
| 32 | QSA compress + Norm + RoPE | `fae10a30f` | `qsa.py` | 直接相关 |
| 33 | GDN/QSA 迁移适配 | `b2a2e0836` / `3118ef0d5` / `71ea580a2` | `gdn.py`、`ops/chunk.py` | 只有调用链经过 QSA 时纳入 |
| 37 | BF16 Matmul NZ | `678e7d9bc` / `25d039102` / `f89419818` | `ascend_config.py` | QSA output projection 或邻接线性层需实测确认 |
| 38 | `build_qsa_metadata` 优化 | `399e516b2` | `qsa_patch.py` | 直接相关 |
| 47/48 | APC 和 QSA 384-token page | `1c4ee6345` | KV layout、QSA tiling | 直接影响 page / cache / tiling |

## 2. 关键 QSA Prefill 证据

### 2.1 QSA Cube

- 1118：`QsaCubeAttention` 约 `49.30 ms/fw`，MBU 约 5%；
- 1125：`QsaCubeAttention` `43.28 ms/fw`；
- 变化约 `−6.02 ms/fw`、`−12.2%`；
- 1125 的 pipe 为 `mte2/mac/vec = 46/21/42`；
- Worklog 归因于 `0162f7fe0`：
  - `DENSE_K_ROWS` 128 → 64；
  - 双 L0A/L0C bank；
  - V 预取；
  - P 拷贝独立 event；
  - dense 路径并入 sparse 流水；
  - tiling key 从 `sharedQk?1:0` 扩为
    `2*numQueryHeads+(sharedQk?1:0)`；
  - 增加 `-mllvm -align-all-functions=8`。

### 2.2 QSA 前处理和 Indexer

- `CloudQsaProlog`：约 `2.58 ms/fw`；
- `CloudQsaCompressGemmaNormMrope`：约 `2.80 ms/fw`；
- `CloudLightningIndexerV2`：约 `2.16 ms/fw`，Vector 主导；
- `build_qsa_metadata`：按真实请求数裁剪，并缓存 producer 谓词和
  block-table strides；
- page 相关路径支持 `page_size=128/384`，APC 细粒度布局与 QSA 384-token
  page 对齐。

## 3. 仅作背景、默认不纳入 Prefill 主方法

以下项虽然名称中含 QSA 或出现在 QSA 周边，但 Worklog 证据属于 Decode，
默认不纳入本 Skill 的 Prefill 优化：

- `CloudQsaSparseAttention` 替代 `CloudQsaPagedGqaA2DHead`；
- `_store_qsa_rows_multi_kernel`；
- `_qsa_gate_sigmoid_mul_elementwise_kernel`；
- Decode QSA paged GQA / MTP draft QKV prolog。

如果新的 Prefill profile 证明这些路径实际被调用，必须重新完成
operator inventory，不能直接复用 Decode 的收益数字。

## 4. 明确排除的错误归因

- 1112 的 MC2 kernel 降低不等于 Prefill 墙钟降低；Worklog 记录其 overlap
  从 1.58x 降到 0.92x，通信收益被抵消；
- 1125 的 P 侧 AG/RS AICPU 壳下降没有在 diff 中得到源码归因，不得把它
  当作 QSA kernel 优化收益；
- 1118 与 1125 的算子聚合口径不同，多变体算子不能直接相减；
- `GroupedMatmul`、`SolveTril`、`CausalConv`、`CloudQsaProlog` 等已经接近
  各自带宽或 Vector 上限时，不能仅凭低 MBU 继续做 tiling。
