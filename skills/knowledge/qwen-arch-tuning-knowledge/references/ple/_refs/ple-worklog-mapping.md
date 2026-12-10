# PLE Worklog Mapping

## 1. 来源与边界

来源：`qwen38_optimization_worklog.md`，代码基线为
`vllm-ascend-fork/qwen3.8-next-ja-fast`，历史硬件证据为 Ascend 910C。
本文只提取“额外特征检索与增强”相关项，不把 QSA/MoE 的一般优化归入 PLE。

## 2. 核心 PLE 措施

| 方法 | Worklog 项/commit | 关键位置 | 证据 |
|---|---|---|---|
| PLE offload | #44, `fce1457c6` / `2d690b5dc` | `ple_offload.py`, `model_runner_v1.py` | PLE 表放 pinned host/UVA，避免占用 device |
| PLE 多流预取 | #45, `fce1457c6` | `ngram_embedding.py`, `ple_offload.py` | lookup 在 `_prefetch_stream`，1114 为 stream 39 |
| PLE gather 直写 | #46, `2b27292f5` | PLE patch / `ngram_embedding._lookup` | cloud lookup 直接写 output，消除 copy |
| PLE short-conv | #42, `b80db398e` / `ac5936d94` / `906634e0f` | `models/qwen4_exp/ple.py` | dilated depthwise conv + SiLU 融合，并 slim 准备 |
| PLE gate | #43, `2cd77ab99` | `ple_offload.py` | norm + gate + sigmoid 融合 |

### 2.1 Worklog 的关键实现事实

- 表规模为 16 heads × 20M rows × 160 columns，device 常驻会挤占 KV cache。
- 当前多流实现只把 **lookup** 放到 prefetch stream；dequant、`key_proj`、
  `value_proj` 仍在主流。
- lookup 是 UVA gather kernel，不是 `copy_(non_blocking=True)`。
- ETP 切表后，各 rank gather 自己的 owner row，再做 ETP all-reduce。
- 1114 profile 中 `CloudLookupPleEmbedding` 1/fw、stream 39；
  `_lookup_ple_embedding_from_pinned_kernel` 为 0；hash/short-conv/gate 在主流。
- PLE 相关从 4.19 ms 降至 0.35 ms，但这一数字需以同口径基线复采确认。
- short-conv/gate 只覆盖 BF16 和固定 kernel size，不满足条件回退原路径。
- PLE 只有一层，融合收益上限是固定的小算子成本，不能外推为整网收益。

## 3. 邻近视觉特征增强

Worklog 还记录了图片特征链：

- `a90e86962`：预处理分阶段下沉、image token 稀疏化、idar 压缩；
- `71a2dca9c`：ViT reshape/norm/transpose/slice 融合；
- `efcef42b0`：OnePass Patch Fusion，normalize + layout + patchify 一次遍历，
  910 host CPU 实测 6.8–18.3×；
- `870bfb238`：sidecar 进程承接预处理，ZMQ 异步请求，失败回退进程内路径。

这些方法改变的是图像特征生产或请求 CPU 路径，必须单独测视觉质量、
CPU/IPC 和 TTFT，不能与 PLE lookup 的 ms 直接相加。

## 4. 不应误归因的内容

- `CloudQsaSparseAttention`、QSA Cube、QSA compress 是 QSA 路径；
- `CloudMoeFusion`、HC、GDN 是下游模型计算；
- profile 中的 kernel 出现只证明路径生效，不证明收益来自当前 commit；
- Worklog 明确指出 docstring 中的 `VLLM_ASCEND_PLE_EARLY_PREFETCH` 当前不存在，
  不得把它当作真实开关。
