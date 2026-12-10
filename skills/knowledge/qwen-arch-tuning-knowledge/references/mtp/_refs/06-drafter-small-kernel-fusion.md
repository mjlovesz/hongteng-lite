# MTP drafter 小核融合

## 优化原理

将 draft 路径中固定的小算子链合并：

- A：QKV split + GemmaNorm + mRoPE + gate；
- B2：轮间 ids/positions/hidden、clamp、尾部清零；
- C：vocab shard 本地 argmax，仅 gather `[rows,2]`。

目标是减少 launch 数量、临时张量和小粒度同步，而不是改变 MTP 数学。

## 适用条件

- Qwen3.8 MTP draft 布局；
- A 的检查包括 draft model、3/6 heads、单 KV head、head_dim=256、
  mRoPE `[11,11,10]` 等布局条件；
- C 仍要求 greedy、连续 vocab shard；
- 不满足约束必须回退原始 Triton/PyTorch 链。

## 实现位置与关键代码

- `mtp_qkv_prolog.py`：A；
- `next_round_prep.py`：B2；
- `argmax_top1.py`：C；
- `qsa.py`：draft prolog gate；
- 门控：`VLLM_ASCEND_MTP_DRAFT_FUSION`。

## 性能证据

`a6445fe01` 提交自测：stream564 `3497→3182 µs/step`（−9.0%），kernel
数量 `384→254`（−34%），acceptance `2.15` 不变，ITL −0.15 ms/token。
1118 profile 可见五类 draft Triton kernel，且旧 argmax/簿记链消失。

## 回退与风险

profile 中出现新 kernel 才能证明开关生效。布局约束、capture bucket、dtype
不匹配时回退；独立验证 acceptance 和 padding 清零。
