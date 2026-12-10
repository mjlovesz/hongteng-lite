# 异步流、D2H 重叠与 probe 安全

## 方法标识

- `PRIMARY_METHOD`: `ASYNC_STREAM_OVERLAP`
- Worklog：#6、#9、#14、#15、`0e206f391`、§3.2.1、§3.2.4、§3.2.7

## 优化原理

把不依赖主流结果的 metadata、bookkeeping 或独立专家计算放入独立 stream，并用明确
的入口 wait 和出口 event 保证数据依赖。能力 probe 在 model build 阶段完成并由全 rank
同步，避免第一次业务请求触发集合通信或 EI0006 hang。

## 适用条件

- D2H 只在下一 step 才被消费；
- metadata 只依赖已写入的 device 张量；
- shared expert 与通信使用资源正交；
- probe 只需要一次，且可在 build 阶段安全建立通信链。

## 实现位置

- `attention/attention_v1.py`
- `spec_decode/llm_base_proposer.py`
- `worker/model_runner_v1.py`
- `model.py`、`shared_experts.py`
- `hc_sp.py` 的 TP-edge probe

## 关键代码

```python
metadata_stream.wait_stream(main_stream)
with torch.npu.stream(metadata_stream):
    build_metadata(...)
metadata_event = metadata_stream.record_event()
main_stream.wait_event(metadata_event)
```

```python
sampling_done_event.record()
update_states_after_model_execute(...)  # 与 bookkeeping/D2H 重叠
```

probe：

```python
probe_result = run_probe_at_model_build()
probe_result = all_reduce_bool(probe_result)
enable_fused_path = probe_result.all_true
barrier()
```

## 性能/稳定性证据

- zero-bubble 避免 decode 每步 `seq_lens.tolist()` D2H；Worklog 记录 host 同步可使
  launch 延迟放大至约 5×。
- draft metadata 多流实测 overlap 时间减少 `468 µs`，约 `1.6%` 的 1114 D step。
- D2H 重叠消除了约 `11.5 ms` 的下一步 `_prepare_inputs` 阻塞。
- `0e206f391` 将 TP-edge probe 从首次运行移到 model build 并加 barrier，避免 EI0006
  启动挂死；收益不能只看 kernel，要看首请求稳定性。

## 验证与回退

检查 event 的 producer/consumer、跨 stream 读写、全 rank probe 结果和异常路径。
任何同步次序不确定时回退单流/同步 D2H；probe 失败必须全体关闭融合，而不是部分 rank
继续执行。
