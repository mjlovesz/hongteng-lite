# QSA Decode Worklog Mapping

## 范围

本目录只提取 Worklog 中与 Qwen3.8 QSA Decode 直接相关或会改变 QSA Decode
墙钟的措施。Prefill-only 的 QsaCubeAttention 重写单独标为边界项。

## 方法目录

| 方法 | Worklog | 主要位置 | 证据 |
|---|---|---|---|
| D-head sparse attention | `90af14143` | `models/qwen4_exp/qsa.py` | `CloudQsaSparseAttention` 15/step，0.51 ms |
| QSA store R2-A/C | `fccc4256b` | `ops/triton/qwen4_exp/qsa.py`、`models/qwen4_exp/qsa.py` | 75→30/step |
| QSA gate 融合 | `71c71898f` | `ops/triton/qwen4_exp/qsa.py` | P 0.74 ms/fw，D 12/step |
| per-request metadata R2-D | `fccc4256b` | `ops/triton/qwen4_exp/qsa.py`、`qsa_patch.py` | 2/step |
| metadata 8-entry tile | `7cbdf0126` | `params/qsa_patch.py` | 49.26→5.83 µs/call |
| Li→QSA direct metadata | `7922521cc`、`eff60b06a`、`bfba4e256` | `dhead_direct_metadata.py`、`lightning_indexer.py`、`qsa.py` | 省 GatherV3/cat/contiguous，profile 未确认命中 |
| QSA kernel/Prolog/layout | `c7659b9cf`、`d92218705`、`3ad3ef8c5` 等 | `csrc/attention/qsa_cube_attention`、`qsa.py` | page 128/384、去同步、Prolog 融合 |
| zero-bubble/draft metadata | `6e635bde5`、`8f3b069c7` | `attention_v1.py`、`llm_base_proposer.py` | 消除 D2H；draft metadata 独立流 |
| PD TP/KV layout | `1ac165b78`、`b307e1469`、`f10bba726` | `qsa.py`、`qsa_cube_attention_tiling.cpp`、`mooncake_connector.py` | 修异构 TP 精度/布局风险 |

## 关键基线与口径

- 1118：QSA Decode 相关 `CloudQsaPagedGqaA2DHead` 约 0.54 ms/step。
- 1125：`CloudQsaSparseAttention` 0.51 ms/step，15 次/step；旧算子消失。
- QSA store：旧 `_store_qsa_rows_kernel` 75 次/step，新 multi kernel 30 次/step。
- `CloudQsaProlog` 12 次/step；它不是 `CloudQsaSparseAttention` 的同一个 kernel。
- 1125 Decode 计算 26.10 ms/step，kernel 累计 28.59 ms/step，step wall-clock
  22.05 ms；重叠度 1.30×。

## 不应误记为 QSA Decode 收益

- `QsaCubeAttention` 43.28 ms/fw、−12.2% 是 Prefill-only；
- `CloudQsaCompressGemmaNormMrope` 的 2.8 ms/fw 是 Prefill compress 分支；
- `CloudMoeFusion`、GDN V2 和 HC 优化是 Decode 总体优化，不属于 QSA 方法本身，
  但可作为总 TPOT 归因时的相邻变化记录；
- profile 未出现的 direct metadata、decode SP、F5 不能写成已生效收益。
