# QSA Cube / GBSA Kernel 重写与 Tiling 优化

## 1. 优化原理

QSA Prefill 的 Cube attention 不是普通 dense GEMM，主要成本来自稀疏
KV gather、L0 bank 使用、V 搬运、event 依赖和 dense/sparse 路径没有形成
连续流水。因此不能只看理论 FLOPs 或 HBM 带宽，应围绕：

- 减小 dense K 分块造成的 bank 压力；
- 让 L0A/L0C 访问形成双 bank；
- 提前预取 V，隐藏稀疏 gather；
- 把 P 拷贝从主计算依赖中拆出；
- 将 dense 路径并入 sparse pipeline；
- 用足够细的 tiling key 区分 query-head 和 shared-KV 组合。

## 2. 适用条件

优先用于：

- `QsaCubeAttention` / GBSA 是 Prefill 最大 kernel；
- MBU 很低但 MTE2、MAC、Vector 没有单一 pipe 饱和；
- profile 显示稀疏 gather、L0 bank、V 搬运或 event 等待；
- kernel 调用次数和输入 layout 稳定；
- 有 Ascend C kernel、tiling 和注册修改权限。

不适用于：

- profile 已证明是 AG/RS/HCCL 暴露；
- kernel 已被 graph fallback 或 host sync 主导；
- 只在 Decode 出现的 paged QSA kernel；
- 没有覆盖所有 head、page、shared-KV 和 fallback 的测试条件。

## 3. 实现位置

Worklog 记录：

```text
csrc/attention/qsa_cube_attention/
qsa_cube_attention_tiling.cpp
qsa.py
csrc/cmake/func.cmake（若需要修复 kernel 构建依赖）
```

## 4. 关键代码与检索锚点

Worklog 对 `0162f7fe0` 的关键修改点：

```text
DENSE_K_ROWS: 128 -> 64
L0A/L0C: 双 bank
V: prefetch
P copy: 独立 event
dense path: 并入 sparse pipeline
tiling key: sharedQk?1:0
             -> 2*numQueryHeads + (sharedQk?1:0)
编译选项: -mllvm -align-all-functions=8
```

实现时应在源码中定位对应宏、模板参数、event、tiling key 编码和编译
选项；如果实际代码符号不同，应在报告中列出真实符号。

建议检查：

- K/V gather 的地址和 page stride；
- `numQueryHeads`、shared KV head 的分支；
- page size 128/384；
- L0A/L0C 分配和 double-buffer 生命周期；
- V prefetch 与计算 event 的 wait/set 配对；
- dense 与 sparse path 的输入输出契约；
- tiling key 是否覆盖所有合法组合；
- 非 eligible shape 是否回退原实现。

## 5. 性能证据

Worklog 1125：

| 指标 | 1118 | 1125 |
|---|---:|---:|
| `QsaCubeAttention` | 49.30 ms/fw | 43.28 ms/fw |
| 变化 | — | −6.02 ms/fw，约 −12.2% |
| MBU | 约 5% | 约 6% |
| MTE2/MAC/Vector | 39/18/38 | 46/21/42 |

Worklog 将该收益归因于 `0162f7fe0`，但报告仍应以相同输入、相同
profile 聚合规则重跑 A/B。

## 6. 回退路径

- tiling 不支持的 head / page / layout 回退原始 QSA kernel；
- 编译或注册失败时保留原 CANN 算子；
- event / bank 方案异常时关闭新 tiling key；
- 线上使用环境变量或 dispatch flag 选择旧实现。

## 7. 验收重点

- Q/K/V 的 page、head、stride 边界；
- shared-KV 与非 shared-KV；
- page size 128 和 384；
- 长短 Prefill；
- 单卡和 TP8；
- 输出逐元素误差与生成结果；
- profile 中新 kernel 名称、调用次数和 tiling key 分布。
