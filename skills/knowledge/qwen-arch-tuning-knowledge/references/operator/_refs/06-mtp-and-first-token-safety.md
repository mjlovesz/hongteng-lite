# MTP cache-only、首 token 复用与 P/D 安全时序

## 方法标识

- `PRIMARY_METHOD`: `MTP_FIRST_TOKEN_SAFETY`
- Worklog：#2、#3、#8、#13、#14、§3.1.2–§3.2.3、`419a76db7`

## 优化原理

P 侧只生成 MTP draft KV cache，不必等待完整 draft proposal；首 token 的 KV 参数只在
终止 SSE chunk 注入；D 侧使用独立 draft cache。通过 event 或自然调度延迟保护 cache
写完后再被远端读取，避免“性能提前返回”变成脏读。

## 适用条件

- PD 分离、P 是 KV producer、D 是 MTP consumer；
- MTP cache-only 或 skip spec tokens；
- P/D 使用同一 MTP method、draft 权重和 KV spec；
- 目标是 TTFT/首 token，而不是改变输出语义。

## 实现位置

- `patch/platform/patch_serving.py`
- `worker/model_runner_v1.py`
- `spec_decode/llm_base_proposer.py`
- `models/qwen4_exp/mtp.py`、`qsa.py`
- `mooncake_connector.py`

## 关键代码

```python
def is_terminal_usage_chunk(sse):
    data = json.loads(sse.removeprefix("data: "))
    return not data.get("choices") and data.get("usage") is not None

if kv_producer and is_terminal_usage_chunk(sse):
    attach_kv_transfer_params(sse)
```

P/D contract：

| 项 | P | D | 规则 |
|---|---|---|---|
| MTP method | `mtp` | `mtp` | 必须一致 |
| `enforce_eager` | true | false | 设计要求的相反值 |
| K | cache-only 可 clamp 到 1 | proposal K | buffer 独立，语义必须确认 |
| draft 权重/层 | 同一份 | 同一份 | 必须一致 |
| block/dtype/head | 由 P 决定 | 跟随 | 必须一致 |

## 性能/稳定性证据

- Worklog：async prefill MTP 让首 token 不等待 draft；`1118` draft fusion 自测
  stream `3497→3182 µs/step`、kernel `384→254`、acceptance `2.15` 不变。
- `REUSE_PREFILLED_TOKENS` 修复前会导致整步 eager 回退，产生 `400–600 ms` 尖峰，
  占 `152/2700` 步；这是尾延迟稳定性收益。
- 风险证据：若 P/D MTP 配置不一致，可能 acceptance≈0 或静默变慢，不一定报错。

## 验证与回退

终止 chunk、非终止 chunk、prefix hit、冷请求、P/D 同开同关、draft 权重错误、
高并发低延迟调度逐项测试。若 event/transfer 完成性不能证明，关闭 async/复用，
回退为完整同步路径。
