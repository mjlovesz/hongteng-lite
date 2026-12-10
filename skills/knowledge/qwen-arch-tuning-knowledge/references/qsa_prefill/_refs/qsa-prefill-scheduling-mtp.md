# QSA Prefill 调度、Zero-Bubble 与 MTP 路径

## 1. 优化原理

Prefill 的算子时延不一定全部暴露在 TTFT 中。host 同步、MTP draft、
bookkeeping、D2H 和 graph fallback 可能在 QSA 计算之外制造等待。因此
该方法通过异步化和图命中减少非计算气泡：

- zero-bubble decode / optimistic mask；
- Prefill MTP 只运行必要的 draft；
- proposal 与 D2H / bookkeeping 重叠；
- 首 token 不等待 draft；
- draft metadata 使用独立流（仅当 Prefill 路径实际参与）。

## 2. 适用条件

- step trace 存在 Free、host sync、D2H 或 graph fallback；
- 客户端 TTFT 明显高于 QSA kernel 累计；
- Prefill MTP、首 token 或 proposal 明确在 TTFT 路径；
- QSA kernel 不是第一大可优化项。

不适用：

- 只想降低 QSA Cube 单算子时延；
- 没有可重复的 graph / stream 证据；
- 通过异步化改变 acceptance 或输出语义而未验证。

## 3. 实现位置

Worklog：

```text
model_runner_v1.py
attention_v1.py
llm_base_proposer.py
compilation/breakable_aclgraph.py
```

关键优化项：

| 方法 | commit | 关键点 |
|---|---|---|
| 零气泡异步调度 | `6e635bde5` / `f08cd2719` | `VLLM_ASCEND_ZERO_BUBBLE`，乐观 mask，省 host sync |
| MTP 入图 | `6e635bde5` | proposal / bookkeeping 与 D2H 重叠 |
| Prefill MTP skip | `f08cd2719` / `f1451b89d` | P 侧只跑一个 draft |
| async prefill MTP | `aa4a6e1c4` | 首 token 不等待 draft |
| num accepted D2H overlap | `d8f4a5683` | 消除下一步 `_prepare_inputs` 等待 |

## 4. 关键代码与检索锚点

- `VLLM_ASCEND_ZERO_BUBBLE`；
- `num_prompt_tokens` 和首 token 判定；
- `breakable_aclgraph` 的 MTP 节点；
- `sampling_done_event`；
- `_update_states_after_model_execute`；
- `num_accepted_tokens`；
- proposal / bookkeeping / D2H stream 和 event。

## 5. 性能证据

Worklog 1117：

- P kernel 约 `303.9 ms/fw`；
- Stage 约 `1741 ms`；
- Communication(Not Overlapped) 从 `147.5` 降到 `132.5 ms`；
- 这些是全链路调优证据，不是 QSA 单算子收益。

Worklog 1118：

- async / draft 相关改动后，纯文本客户端 TPOT `13.15 → 11.98 ms`；
- 但客户端收益大于 profile 步墙钟收益，Worklog 明确认为归因存在不确定性。

因此本方法必须以 TTFT、step trace、graph hit 和同步等待共同验收。

## 6. 回退路径

- 关闭 zero-bubble / async env；
- MTP 回退同步 proposal；
- graph 不支持时回退 eager；
- 保留首 token 的正确等待路径。

## 7. 验收重点

- 首 token、acceptance、输出序列；
- graph hit/miss；
- stream/event 配对；
- 请求切换和变长输入；
- TTFT 与 Prefill kernel 的一致性；
- 不将 Decode TPOT 收益写成 Prefill QSA 收益。
