# 首 token KV 复用与提前注入

## 优化原理

PD 分离下，D 通常等 P 完成 KV 写入和传输后才开始建立消费路径。将 `kv_transfer_params`（KV 地址、长度、传输信息）放到 prefill producer 的最终 SSE chunk，D 可以提前建连接和调度，减少首 token 等待。

关键安全原则：只能注入终止 chunk。过早注入会让 D 读取未完成 KV，导致截断或乱码。

## 适用条件

- 采用 KV producer/consumer；
- serving 通过 SSE 发送终止 chunk；
- D 支持首 token KV injection；
- 传输长度、block id 和 `need_truncate` 可由消费端校验。

## 实现位置

- `patch/platform/patch_serving.py`；
- `distributed/kv_transfer/kv_p2p/mooncake_connector.py`；
- `MooncakeConnectorV2` 的 `need_truncate` 和 block 配对逻辑。

相关 commit：`65fa7b455`、`1ee6c9306`、`7114fa3c8`。

## 关键代码

```python
def _is_terminal_usage_chunk(sse: str) -> bool:
    if not sse.startswith("data: "):
        return False
    data = _json.loads(sse[len("data: "):])
    return (
        isinstance(data, dict)
        and not data.get("choices")
        and data.get("usage") is not None
    )

if packaged:
    request._ascend_kv_packaged = True
```

消费端必须按实际传输长度截断后续 block，避免复用上一请求残留 block。prefix-cache 命中时，按 `num_computed_tokens` 对齐本地和远端 token 区间。

## 性能证据

Worklog 结论是“TTFT 下降”的结构性方法，但没有给出一个独立、仅开启该方法的 A/B 数值。因此新环境必须重新测量 TTFT p50/avg、KV transfer duration 和首 token 前的 D 等待时间。

## 风险和回退

- 只对 `kv_producer` 开启；
- SSE 解析失败时不注入；
- transfer params 缺失或长度校验失败时走完整 KV 等待路径；
- 首 token 复用与 prefix cache、FC 请求冲突时，按请求降级。
