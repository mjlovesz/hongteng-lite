# 多模态 OPF/sidecar 与服务健康回退

## 方法标识

- `PRIMARY_METHOD`: `MM_SIDECAR_HEALTH`
- Worklog：#49、#52、#53、`8e228559a`、`a69b5fab4`、`8616c3883`

## 优化原理

把 CPU 图片预处理从推理 worker 解耦：能融合的路径用 OPF 一次遍历，不能满足条件
时回退 HF；更重的预处理放到独立 sidecar，通过有版本协议的 ZMQ/HTTP 异步请求，
sidecar 不可用时回退进程内路径。健康接口必须反映 NPU 节点状态，SHM 缓存按引用计数
回收，避免服务“看似健康”或无条件 clear 导致 crash。

## 适用条件

- 多模态图片预处理占 TTFT 或抢占 P 节点 CPU；
- 请求进程和推理进程需要隔离；
- sidecar 与 worker 可部署同版本；
- OPF 输入存在明确的 RGB/尺寸/.so 前置条件。

## 实现位置

- `patch_mm_opt/csr/qwen_vl_preprocess.cpp`
- `patch_mm_opt/qwen_fused_preprocess.py`
- `patch_mm_opt/sidecar/service.py`
- `patch_mm_opt/sidecar/client.py`
- `patch_mm_opt/sidecar/worker.py`
- `patch_health.py`、`npu_status.yaml`
- SHM cache/refcount 管理

## 关键代码/契约

```python
if so_available and image.mode == "RGB" and size_supported:
    try:
        return fused_preprocess(image)
    except KernelError:
        pass
return hf_preprocess(image)
```

```python
if sidecar_enabled and protocol_version_compatible():
    client.submit_async(request)
    return client.await_result()
return process_in_worker(request)
```

sidecar contract 必须固定协议版本、endpoint、worker 数、超时、请求 ID、结果 dtype/
shape 和取消/重试语义。

## 性能/稳定性证据

- OPF 在 910 host CPU、512×384–1080×1920 实测 `6.8–18.3×`，并以 6/6 尺寸验证
  bit-exact；.so 缺失、非 RGB、超尺寸和 kernel error 均回退 HF。
- sidecar commit 自带请求侧/P 节点日志和精度对比；MM sidecar 修复记录 TTFT
  `386→378 ms`（约 `−6 ms`），但是否开启必须以部署 env 确认。
- `/health` 接入 `npu_status.yaml` 后才能识别节点故障；SHM 改引用计数回收以避免
  无条件 clear crash。

## 验证与回退

测试 sidecar 启停、协议版本不一致、ZMQ 超时、worker 重启、图片异常、.so 缺失、
SHM 多引用和 NPU 故障。回退后比较图像 tensor、image token、TTFT、错误率和资源占用。
