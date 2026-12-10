# KV 传输可靠性、重试与降级

> 该 reference 是传输闭环的可靠性方法。它的首要目标是避免数据丢失、错误复用和进程楔死，不直接等价于性能优化。

## 优化原理

跨 NPU KV 传输必须将失败处理纳入协议，而不是只在调用方等待：

1. 传输失败有限次重试；
2. 重试耗尽后走全量重传或安全降级；
3. 空 group、缺失参数和版本不兼容不能触发空指针；
4. prefix-cache、首 token 复用、MTP cache 必须按请求隔离；
5. 所有 rank 对失败状态作出一致决定。

## 适用条件

- Mooncake/RDMA/共享内存传输存在偶发失败；
- 多 group KV 传输可能部分完成；
- 首 token 复用或 prefix-cache 会复用远端 block；
- 服务必须保证失败时输出正确而不是静默错误。

## 实现位置

- `distributed/kv_transfer/kv_p2p/mooncake_connector.py`；
- `_transfer_kv_cache_all_groups`；
- KV group、block 配对和重试/降级路径。

Worklog 的相关修复：`98a246753` → `9ebed298f`，并包含 Qwen3.8 KV connector 的 `4e5c7f939` 修复。

## 关键代码/策略

```text
transfer all groups
  -> validate group/spec/length
  -> retry up to 3 times
  -> if still failed:
       full retransmit all groups
       or downgrade to safe non-reuse path
```

实现时必须将“部分 group 已写入”与“整次请求可消费”分开，消费端只有在全量 completion 后才可读。

## 性能证据

Worklog 只记录了“重试 3 次并降级”和“v2 改为全量重传 + 空值守卫”，没有单独的延迟/吞吐收益。因此验收指标应是：

- 传输失败注入下的成功率；
- 无乱码、无错误 cache 复用；
- 重试次数、尾延迟和全量重传字节数；
- 正常路径不增加明显的 per-step 开销。

## 验证与回退

- 注入单 group 失败、全部 group 失败、超时、空参数；
- 检查 P/D 不会各自继续执行导致死锁；
- 失败时输出走重新计算/重新传输，而不是读取残留 block；
- 记录 retry、downgrade 和 full-retransmit 计数；
- 对正常路径做 A/B，确认可靠性保护没有改变性能口径。
