# MoeGatingTopK 快路径与 Tournament Top-k

## 1. 优化原理

### Fast path

在无 bias、无额外 output 且 softmax 只用于 top-k 权重的条件下，softmax 的单调性
允许先选 top-k，再对选中值做 shift-renorm：

```text
top-k(x) → exp(x - max) → 除以 selected_sum
```

跳过全量 512 expert softmax。

### Tournament path

当 `E == 512 && k <= 16` 时，用分级 `Sort32/MrgSort4` 归并替代完整 bitonic
sort，减少 top-k 排序工作量。

## 2. 适用条件

- fast path：无 bias、无 out、softmax/renorm 语义满足；
- tournament：`E=512` 且 `k<=16`；
- 输入 dtype、输出权重 dtype 与原路径一致；
- tie-breaking、NaN/Inf 和极值行为已验证。

## 3. 实现位置

`csrc/moe/moe_gating_top_k/op_kernel/moe_gating_top_k_without_group.h`，
关键符号是 `fastPath_`、`tournament_`。相关 commit：`f9a55c8be`。

## 4. 关键代码

```cpp
if (fastPath_) {
    // top-k first, then exp(x - max) / sum
    ...
}
if (expertNum == 512 && topK <= 16) {
    // 16 x Sort32 + hierarchical merge
    ...
}
```

## 5. 性能证据

1125 P profile 中 `MoeGatingTopK` 约 `1.94 ms/fw`；Worklog 记录自测
338→202 µs，约 0.60 倍，实测比值约 0.64。

## 6. 回退和验证

不满足条件时回退全量 softmax/sort。验证 top-k index、renorm 权重和边界值；
特别检查 equal-value 的排序稳定性。该方法与 SP 分片 router 是不同层次：
可以先用 SP 降低行数，再在每行使用 fast path，但一次实验仍只能选一个主优化。
