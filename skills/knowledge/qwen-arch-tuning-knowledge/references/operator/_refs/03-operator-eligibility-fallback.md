# 算子 Eligibility、保护性回退与永久禁用

## 方法标识

- `PRIMARY_METHOD`: `ELIGIBILITY_AND_FALLBACK`
- Worklog：#54、#57、#59、#60、#64、#67、#73、§3.4.6、§3.6

## 优化原理

把融合算子当作“受约束的候选实现”，而不是无条件替换。调用前检查阶段、shape、
dtype、量化、stride、head、token 数、graph 状态和必要依赖；不满足时走原路径。
首次运行时异常可将该 layer 标记为禁用，避免每步反复失败。

## 适用条件

- 自定义/厂商算子仅支持固定 shape、BF16、W8A8 或特定量化；
- prefill 和 decode 的 M/T 形态不同；
- graph capture 期间不能动态打包或创建 buffer；
- 超长 page table 会触发 native tiling 错误；
- 新融合算子存在 legacy backend 或 import 缺失。

## 实现位置

- `ops/fused_moe/moe_comm_method.py`
- `ops/gdn.py`、`ops/gdn_fused_outproj.py`
- `models/qwen4_exp/qsa.py`
- `ops/triton/qwen4_exp/qsa.py`
- `patch_mm_opt/qwen_fused_preprocess.py`

## 关键代码

```python
def can_use_fused(x, *, stage, dtype, shape, compiling):
    return (
        stage == "decode"
        and x.dtype == torch.bfloat16
        and shape.m % 4 == 0
        and not compiling
        and required_op_available()
    )

if can_use_fused(...):
    try:
        return fused_op(...)
    except (RuntimeError, ImportError):
        layer._fused_disabled = True
return original_op(...)
```

Worklog 中的具体保护：

- `CloudMoeFusion`：decode-only + MC2 + W8A8，并排除 dynamic EPLB、LoRA、非零
  `swiglu_limit` 等；
- GDN norm/outproj：`M∈[4,64] && M%4==0`、BF16、无 bias、固定 head/stride；
- QSA D-head：`compress_ratio==4 && token_topk==2048`；
- QSA R2-A：各目标 `min(slot, rows)` 不一致时不写，返回 `False` 顺序回退；
- QSA cube：page table `>176` 回退 Triton，避免 EZ1008；
- PLE/OPF：.so 缺失、非 RGB、超尺寸或 kernel error 回退 HF；
- GDN v2：`ImportError` 回退 v1，v2 缺失时恢复前置 `zeros`。

## 性能/稳定性证据

- `CloudMoeFusion`：dispatch/combine/GEMM 相关项 `8.48→0.52 ms/step`，新增融合
  `6.26 ms/step`；D 步墙钟 `28.6→22.05 ms`，收益来自减少跨 kernel 同步暴露。
- GDN v2：`0.78→0.55 ms/step`；norm/outproj 新增 `0.48 ms/step` 并消失
  `CloudRmsnormSilu`。
- QSA R2：store kernel `75→30/step`，但 shadow 必须零初始化；非满足条件必须回退。
- 超长 prompt 保护本身没有独立收益数字，验收指标是“不出现 native tiling crash，
  并且回退路径输出与基线一致”。

## 验证与回退

覆盖每个条件的 true/false 边界，记录 `eligible_calls`、`fallback_calls`、异常次数
和 fallback reason。禁止静默降级；至少在 debug/统计日志中说明原因。
