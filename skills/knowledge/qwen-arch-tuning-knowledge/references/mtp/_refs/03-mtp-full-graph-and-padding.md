# MTP FULL graph 与 padding 初始化

## 优化原理

将整个 `_run_merged_draft`（融合输入、MTP forward、采样）作为一张 FULL
ACL graph 捕获，而不是让每个内部阶段分别触发捕获。捕获期间内层
`BreakableACLGraphWrapper` 直接执行 runnable，避免嵌套捕获。

capture bucket 通常大于真实 batch，因此每次 replay 必须清零 padding 行，
防止上一次 target 的脏数据进入 draft QSA。

## 适用条件

- D 侧 graph、固定 draft K 和稳定 bucket shape；
- D `enforce_eager=false`，P cache-only 保持 eager；
- 需要保证 `input_ids`、positions/mrope、hidden_states、inputs_embeds 的
  padding 段每次 replay 被初始化。

## 实现位置与关键代码

- `compilation/breakable_aclgraph.py`：捕获期间绕过嵌套捕获；
- `llm_base_proposer.py:813-825`：FULL graph wrapper；
- `llm_base_proposer.py:286`：`use_cuda_graph`；
- `model_runner_v1.py`：padding 清零。

```python
if self.method == "mtp" and input_batch_size > batch_size:
    self.input_ids[batch_size:input_batch_size].fill_(0)
    self.positions[batch_size:input_batch_size].fill_(0)
    self.hidden_states[batch_size:input_batch_size].fill_(0)
```

## 性能证据

Worklog 记录 proposal 入图后可与 bookkeeping D2H 重叠；反例中未清零 padding
使 acceptance 从约 `2.07` 降到 `1.37`，说明初始化是正确性门禁而非可选微优化。

## 回退与风险

shape 不稳定、capture 失败或 padding 无法清零时回退 eager。MRV2 若已有
`decode_cudagraph_manager`，复用其 FULL graph，不重复移植 v1 wrapper；仍需
复测 padding 与 FULL/PIECEWISE 模式差异。
