# QSA Prefill BF16 Matmul NZ 与权重布局

## 1. 优化原理

BF16 Matmul 使用 NZ 权重布局可以改善 Ascend Cube 访存和数据排布，
但它不是 QSA Prefill 的默认主方法。只有当 profile 证明 QSA output
projection 或紧邻线性层由权重搬运、格式转换或 Matmul layout 主导时，
才应选择该方法。

## 2. 适用条件

- 目标 Matmul 明确走 BF16；
- profile 有 Matmul / TransData / weight layout 热点；
- 目标权重确实是 NZ，且没有重复转换；
- QSA Cube、Prolog、Indexer 和通信不是更高优先级。

不适用：

- 目标路径没有 TransData 或 NZ 相关证据；
- M=1 GEMV 延迟主导但无法形成带宽聚合；
- 只凭“所有 BF16 Matmul 都开 NZ”推断 QSA 已受益。

## 3. 实现位置

Worklog：

```text
ascend_config.py
qsa.py / GDN 线性层调用链
```

关键 commit：

```text
678e7d9bc / 25d039102 / f89419818
```

## 4. 关键代码与检索锚点

- `ascend_config.weight_nz_mode`；
- BF16 Matmul 权重加载；
- QSA output projection 的实际调用；
- TransData 是否出现；
- 权重 shape、K/N 对齐；
- 预处理和 runtime 是否重复布局转换。

## 5. 性能证据

Worklog 1125 对 Decode 共享专家 down 的分析显示：

- M=1 GEMV 只有约 `38–52 GB/s`；
- 该问题被判断为小 DMA / launch 粒度的延迟受限；
- 链路没有 TransData，与 NZ 无关。

这条证据说明：低带宽不自动证明 NZ 可以解决问题。QSA Prefill
必须单独采集目标 Matmul 的 shape、layout 和 TransData。

## 6. 回退路径

- 关闭 `weight_nz_mode`；
- 使用原始权重布局；
- 保留转换前后 shape 和 dtype；
- 不支持的权重或 shape 回退原 Matmul。

## 7. 验收重点

- 权重数值和 layout；
- output projection 精度；
- TransData 次数；
- Cube/MTE2 利用率；
- Prefill forward、TTFT 和端到端收益。
