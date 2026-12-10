# QSA Store R2-A/R2-C

## 优化原理

Decode 每层 rows 很少，却要向多个 QSA cache 目标发射多个 store kernel。
R2-A 用 `which ∈ {0,1,2}` 的二维 grid 在一次 launch 中写 2~3 个目标；
R2-C 用持久的 `topk_indices_buffer[rows,512]` 和 `_r2c_bounds[rows,2]`
替代 `[rows,514]` 的 `cat` 与重复 contiguous。

## 适用条件

- 多个目标的 `min(slot, rows)` 完全一致；
- rows、slot、dtype、device 和目标 cache layout 匹配；
- graph capture 时 shadow buffer 已零初始化。

条件不满足时 multi kernel 必须返回失败，由调用方顺序回退。

## 实现位置

- `ops/triton/qwen4_exp/qsa.py`
- `models/qwen4_exp/qsa.py`
- commit `fccc4256b`
- 门控：`VLLM_ASCEND_QSA_R2_FUSION`

## 关键代码

```python
ok = _store_qsa_rows_multi_kernel(
    rows, slots, which, topk_indices_buffer, bounds_buffer)
if not ok:
    _store_qsa_rows_kernel_sequential(...)
```

kernel 内按 `which` 选择目标，使用 constexpr 定宽；不能把不同长度目标强行
写入同一分支。

## 性能证据

1125：`_store_qsa_rows_kernel` 从 75 次/step 消失，
`_store_qsa_rows_multi_kernel` 为 30 次/step。该收益主要来自 launch 数减少。

## 风险与验证

- 2/3 个目标组合、slot 与 rows 边界；
- fallback 是否真正执行；
- graph capture/replay 的 shadow 生命周期；
- cache 内容、bounds 和下一步 attention 输出一致。
