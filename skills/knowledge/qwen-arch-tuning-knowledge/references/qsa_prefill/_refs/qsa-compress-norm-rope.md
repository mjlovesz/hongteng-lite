# QSA Compress + Norm + mRoPE 融合

## 1. 优化原理

QSA 压缩 attention 的 q/k 压缩、GemmaNorm 和 cos/sin RoPE 如果拆成
多个 kernel，会产生中间 tensor、重复访存和 launch 开销。融合后在一个
算子中完成压缩 attention 的 q/k norm 与 mRoPE，减少中间结果写回。

## 2. 适用条件

- profile 出现 `CloudQsaCompressGemmaNormMrope` 或其拆分链；
- QSA Cube 之外，压缩 / Norm / RoPE 链是主要 Prefill 热点；
- 输入 head、head_dim、rope 形状和压缩比例固定；
- 可以严格执行 eligibility 检查并提供 fallback。

不适用：

- QSA Cube 仍是主要瓶颈且该链占比很小；
- 输入形态超出 cloud op 的支持范围；
- 不能保证 Norm 和 RoPE 的累加、旋转顺序与原实现一致。

## 3. 实现位置

```text
qsa.py
```

Worklog 优化项 #32，commit `fae10a30f`：

```text
cloud_qsa_compress_gemma_norm_mrope
带硬限制 eligibility 检查
不满足时自动回落
```

## 4. 关键代码与检索锚点

检查以下逻辑：

- 压缩 attention 的 q/k 输入；
- GemmaNorm 的 scale、epsilon 和累加 dtype；
- cos/sin RoPE 的位置、广播和旋转半维；
- eligibility 条件；
- cloud op 与 fallback 的 dispatch；
- 输出 layout 是否与 QSA Cube 直接匹配。

推荐的代码结构语义：

```text
if qsa_compress_norm_mrope_eligible(inputs, config):
    return cloud_qsa_compress_gemma_norm_mrope(...)
return original_compress_norm_rope(...)
```

函数名仅为结构示意，必须以实际源码为准。

## 5. 性能证据

Worklog 1125：

- `CloudQsaCompressGemmaNormMrope`：约 `2.80 ms/fw`；
- 1118 约 `2.82 ms/fw`；
- 该项在两批数据中基本持平，Worklog 没有把 1125 的整体收益归因
  于本方法；
- 实施后必须报告 kernel 数量、总字节量、单项时延和端到端收益。

## 6. 回退路径

- eligibility 失败回退原始压缩、Norm、RoPE；
- 保留旧实现的 dtype 和输出 layout；
- 新 op 运行异常时由环境开关关闭。

## 7. 验收重点

- BF16 输入、FP32 累加；
- 极小值、零值、长序列；
- cos/sin 边界位置；
- 压缩比例和 head_dim 边界；
- 输出逐元素误差；
- 与 QSA Cube 的输入接口一致性。
