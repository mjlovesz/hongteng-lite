# Graph capture/replay 稳定性

## 方法标识

- `PRIMARY_METHOD`: `GRAPH_CAPTURE_STABILITY`
- Worklog：#7、#8、`419a76db7`、`421f99b7d`、`c89b08b1e`、§3.2.2

## 优化原理

让 graph 的输入 shape、buffer 内容、capture 层级和运行模式稳定。禁止 nested capture；
capture bucket 中未被当前 batch 覆盖的 padding 行每次 replay 都显式清零；首 token 复用
改变 token 计数时必须保持 FULL decode graph 的判定。

## 适用条件

- MTP proposal 入 FULL graph；
- `batch_size < input_batch_size` 的 capture bucket；
- P eager、D graph 的 PD 部署；
- 首 token/prefix reuse 会改变 `num_prompt_tokens`；
- 出现 graph miss、eager 尖峰、acceptance 降低或脏输出。

## 实现位置

- `compilation/breakable_aclgraph.py`
- `model_runner_v1.py`
- `llm_base_proposer.py`
- `compilation/aclgraph` wrappers
- `attention_mask.py`

## 关键代码

```python
def __call__(self, *args, **kwargs):
    ctx = get_forward_context()
    if getattr(ctx, "capturing", False):
        return self.runnable(*args, **kwargs)  # 不嵌套捕获
    return super().__call__(*args, **kwargs)
```

```python
if method == "mtp" and input_batch_size > batch_size:
    input_ids[batch_size:input_batch_size].fill_(0)
    positions[batch_size:input_batch_size].fill_(0)
    hidden_states[batch_size:input_batch_size].fill_(0)
    inputs_embeds[batch_size:input_batch_size].fill_(0)
```

metadata 使用静态上界构建，确保 replay shape 固定。运行期检查 FULL graph 的
`num_prompt_tokens`/hybrid 判定，避免首 token 复用打断 decode 图。

## 性能/稳定性证据

- Worklog：nested capture 会触发 `Cannot register the state during capturing stage`。
- padding 脏数据曾使 draft acceptance 从约 `2.07` 降至 `1.37`。
- 首 token graph miss 曾造成 `400–600 ms` 尖峰，修复后影响只剩新请求首步。

## 验证与回退

覆盖 bucket 边界、空 padding、连续 replay、首 token 复用、prefix hit、FULL/PIECEWISE、
P eager/D graph。发现 graph hit 下降或 acceptance 变化时，先关闭新路径并比较 eager
golden，再定位 buffer 初始化和判定逻辑。
