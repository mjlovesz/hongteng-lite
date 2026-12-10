# KV transfer 重试、全量重传与降级

## 方法标识

- `PRIMARY_METHOD`: `TRANSFER_RELIABILITY_FALLBACK`
- Worklog：`98a246753`、`9ebed298f`、`f10bba726`、附录 §2019–§2042

## 优化原理

把一次 KV transfer 失败从“无限等待/楔死/静默读脏数据”变成有限次重试后可观测降级。
部分 group 失败时优先保证完整 transfer contract：清理空值、按所有 group 全量重传，
而不是只重传一个不完整的 group。

## 适用条件

- Mooncake/PD 传输偶发失败、超时或返回空句柄；
- 多 group、多 cache spec、prefix cache 和 MTP cache 同时传输；
- 失败后 decode hang 或输出乱码；
- 首 token 提前返回和传输长度截断同时存在。

## 实现位置

- `mooncake_connector.py`
- `_transfer_kv_cache_all_groups`
- `need_truncate`
- P/D 传输 worker 和 connector 的错误处理路径

## 关键代码

```python
for attempt in range(3):
    result = transfer_all_groups(...)
    if result.complete and result.contract_valid:
        return result
    clear_partial_handles(result)
    backoff(attempt)

return fallback_to_original_path(reason="kv_transfer_failed")
```

消费端必须检查传输长度：

```python
if packaged and need_truncate:
    blocks = blocks[:actual_transferred_blocks]
```

## 性能/稳定性证据

- Worklog 明确记录旧路径“传输失败无重试/可能楔死”，新路径重试 3 次并降级，
  v2 使用全量 group 重传和空值守卫。
- 该方法没有独立的 latency 收益数字；性能验收是重试成功率、失败请求完成率、
  P99/超时率不回退，同时正常路径不增加明显重试开销。

## 验证与回退

注入网络/connector 失败、单 group 失败、空 handle、部分 block、超时和重复请求。
要求所有 rank 得到一致的启用/降级结论；降级后输出必须与原始路径一致，不能继续读
半成品 cache。
