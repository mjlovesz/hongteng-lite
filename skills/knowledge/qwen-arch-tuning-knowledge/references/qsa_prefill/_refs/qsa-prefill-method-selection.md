# QSA Prefill 瓶颈到单一主方法的选择规则

## 1. 决策原则

优化方法必须由测量证据触发。每轮只选择一个主方法：

```text
profile -> classify -> rank -> choose one -> implement -> validate
```

不要把“可以优化”当成“本轮应该优化”。

## 2. 优先级矩阵

| 优先级 | 证据 | 主方法 | 不应优先的方法 |
|---:|---|---|---|
| P0 | QSA Cube/GBSA 最大；低 MBU；稀疏 gather / L0 / V 等待 | Cube kernel + tiling | NZ、通信、MTP |
| P1 | Prolog 小链、Norm/RoPE/压缩占比较大 | Prolog 或 compress fusion | Cube 重写 |
| P1 | Indexer Vector / gather / metadata 主导 | LightningIndexerV2 | 盲目 Cube tiling |
| P1 | page rebuild、fill、metadata、layout copy 主导 | layout/cache/metadata | 改计算 kernel |
| P2 | Communication(Not Overlapped) 高，AG/RS 暴露 | communication fusion | 单算子 micro-tune |
| P2 | Free、host sync、graph fallback 高 | scheduling / MTP | 仅改 kernel |
| P3 | 目标 Matmul 明确被 layout/TransData 主导 | NZ / weight layout | 猜测性 NZ |

## 3. 量化排序

对每个候选计算：

```text
priority_score =
  exposed_time
  × reproducibility
  × expected_saving
  × implementation_confidence
  ÷ validation_risk
```

其中：

- `exposed_time`：真正暴露在 Prefill wall-clock 的时间；
- `reproducibility`：两轮 profile 是否稳定；
- `expected_saving`：基于 micro-benchmark 或历史证据；
- `implementation_confidence`：是否已有代码路径和回退；
- `validation_risk`：layout、精度、通信和 shape 风险。

不得用“理论极限”单独排序。Worklog 中 QSA Cube 的理论 roofline
不适合直接解释稀疏 gather 延迟，必须结合流水和 event。

## 4. 选择记录模板

```markdown
## 本轮唯一主方法
- 方法：
- 触发算子：
- 当前暴露时间：
- 瓶颈分类：
- 证据文件：
- 预期收益：
- 选择原因：

## 本轮不做
- 候选：
- 不选原因：

## 回退
- 关闭开关：
- 原始路径：
- 触发条件：
```

## 5. 典型判定

### QSA Cube

若 `QsaCubeAttention` 约 43–50 ms/fw，其他 QSA 子项约 2–3 ms/fw，
优先 Cube kernel。Worklog 的 1125 数据属于此类。

### Prolog / Compress

若 Cube 已优化或不占主导，而 Prolog、compress、Norm、RoPE 的小算子
链在 trace 中有明显 launch / copy 暴露，再选择融合。

### LightningIndexerV2

若 indexer 约 2 ms/fw 但 Vector / gather / metadata 在当前 shape 变成
主要剩余瓶颈，选择 indexer 分片或 metadata。

### 通信

若单算子计算已稳定，且 Communication(Not Overlapped) 远大于计算优化
可节省的时间，选择通信内聚；先做 T_comm/T_compute 隔离。
