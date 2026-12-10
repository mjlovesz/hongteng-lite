# QSA Prefill Prolog 融合

## 1. 优化原理

将 QSA Prefill 前置的 QKV split、RMSNorm、mRoPE、gate 等小算子合并，
减少中间 tensor 往返、kernel launch 和 host 调度。Worklog 中 Prolog
经历了两次 revert 后重做，说明该方法必须严格处理 shape、head 和布局
契约，不能只把多个函数机械拼接。

## 2. 适用条件

选择该方法的条件：

- profile 中 `CloudQsaProlog` 或对应原生链占据显著 Prefill 时间；
- 多个小 kernel 串行，launch 或中间搬运明显；
- QKV、GemmaNorm、mRoPE、gate 的输入布局稳定；
- 目标 shape 满足 fused op 的 eligibility；
- QSA Cube 本体不是当前第一大瓶颈。

不适用：

- QSA Cube 占绝大多数时间；
- Prolog 已经接近带宽 / Vector 饱和；
- 输入包含未支持的 head、rope layout 或动态 shape；
- 只能通过删除校验强行走融合路径。

## 3. 实现位置

```text
qsa.py
main_prolog.py
```

Worklog 对应优化项 #26、#27：

```text
cloud qsa_prolog / split_rms_mrope_gate
Triton qsa_main_prolog 作为兜底
env: VLLM_ASCEND_ENABLE_CLOUD_QSA_SPLIT_RMS_MROPE_GATE
```

## 4. 关键代码与检索锚点

应定位：

- QSA Prefill 分支的 Prolog dispatch；
- `split_rms_mrope_gate` 的输入输出；
- cloud op eligibility 检查；
- Triton fallback；
- env gate；
- Q/K/V head、head_dim、rope 参数；
- stream、event 和输出 tensor 生命周期。

建议保留如下结构语义：

```text
if eligible_for_cloud_qsa_prolog:
    cloud_qsa_prolog(...)
else:
    qsa_main_prolog(...)  # fallback
```

实际实现不得照抄上述伪代码的函数名，应以当前仓库符号为准。

## 5. 性能证据

Worklog 1125：

- `CloudQsaProlog`：约 `2.58 ms/fw`；
- 1118 同名项约 `2.58 ms/fw`；
- Worklog 没有给出该项在 1125 的独立收益，因此不能宣称本项带来
  1125 的总体收益；
- 该方法的收益应通过 fused 前后 kernel 数量、中间搬运和单项时延验证。

## 6. 回退路径

- 不满足 head、head_dim、rope 或 layout 条件时走 Triton / 原始链；
- cloud op 编译、注册或运行失败时关闭 env gate；
- 保留原始 QKV split、Norm、RoPE 和 gate 的逐算子实现。

## 7. 验收重点

- Q/K/V split 边界；
- GemmaNorm 的累加精度；
- mRoPE cos/sin 的 dtype 和位置编码；
- gate 输出及 stride；
- random、边界 token、长序列；
- fused 和 fallback 的逐元素结果。
