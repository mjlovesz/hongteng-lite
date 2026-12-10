# HC Prefill 融合与 token packing

## 优化原理

HC 的 `combine/norm/gate/SiLU` 原本由 Python 分解为多段流水并访问逐 token 的 down/up 权重。Prefill 的 token 数大时，数据搬运和中间 tensor 物化占主导；将其改为 cloud HC 三件套、HC cube/vector kernel，并按阈值把 down/up 索引打包为 lazy cache，可减少 launch、指针访问和中间结果。

Worklog 证据：#21–#25；`d806ff85e`、`1b335c343`、`0dae32133`、`cdd2e65b1`、`c680edab9`、`3f9e50451`。1114 P 出现 `CloudCombineMix` 95 次/forward、`CloudMix` 3 次/forward，未出现未融合的 `_hc_combine_norm`/`_hc_gate_mix` 序列。

## 适用条件

- Prefill 或 MTP prefill，token 数通常大于 32；
- HC-SP 行切分和 TP8 tiling 约束已满足；
- cloud op 的输入 layout、dtype 和 head/row 形状在 eligibility 范围内；
- 能接受 MTP step0 保留独立分支和未融合回退。

Decode `M=4` 不应直接复用 prefill 大 M 的 `CloudCombineMix`：Worklog 记录其固定/tile 开销主导，decode 应选择小 token 专用方案。

## 实现位置与关键代码

- `hyperconnection.py`：cloud HC 路由、`_PACK_MIN_T=32`、`_mix_weights()`；
- `hc_new.py`：打包/解包和缓存生命周期；
- `hc_sp.py`：HC-SP 行归属和融合 kernel 接入；
- `csrc/attention/hc_cube_vector/`：Ascend C cube/vector kernel；
- `mtp.py`：MTP prefill step0 单独调用。

```text
if num_tokens > _PACK_MIN_T:
    packed = _packed_mix_weights(lazy=True)
    # bit0=down, bit1=up; one forward lifetime
else:
    use_original_per_token_path()
```

## 性能证据

- 1114 P：`CloudCombineMix` 95 次/forward，融合路径命中；
- HC 三件套曾使 decode GR 从 7.6 降到 1.3 ms/step，但该证据说明的是小 token fallback 路径，不代表 prefill cloud op 可直接用于 decode；
- 1125 P：`CloudCombineMix` 23.11 ms/fw，仍是未充分重叠的特征混合热点，应以同一口径 A/B。

## 验证与回退

覆盖 TP8、MTP step0、非整除 token、`num_tokens<=32`、不同 `hc_lowrank/hc_count`。融合失败或 shape 不满足时回退 Python/Triton 原路径；profile 必须出现目标 cloud kernel 和预期调用次数。
