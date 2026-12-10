# Visual Feature Enhancement

## 1. 图片预处理下沉、token 稀疏化与 idar

### 原理

图片 decode/resize/normalize 在 CPU 会阻塞请求；图片展开过多 image token
会放大 Prefill attention 和 MoE。将预处理分阶段下沉，使用 idar 压缩，并
保留关键 patch 以减少 token。

### 实现位置

- `patch_mm_opt/phase1.py`
- `patch_mm_opt/phase2.py`
- `patch_mm_opt/idar.py`
- commit：`a90e86962`

### 性能与风险

该方法改变输入 token 数，必须同时测 TTFT、Prefill、显存和视觉质量。稀疏化
是有损方法，不能以 kernel 数减少替代质量验收。

## 2. ViT 融合算子

### 原理

将 ViT 前后处理中的 reshape、norm、transpose、slice 小算子合并，减少 launch
和中间张量。

### 实现位置

- `patch/worker/patch_qwen3vl.py`
- commit：`71a2dca9c`

### 证据

Worklog 记录该 patch 约 427 行，并配有 1048 行 UT；具体收益应以目标输入和
新 profile 复采，不能从代码规模推导。

## 3. OnePass Patch Fusion

### 原理

HF 路径通常多次遍历图像：normalize -> HWC/CHW layout -> patchify。C++ NEON
加 OpenMP 将三趟合为一趟内存遍历，并通过 ctypes 调用。

### 实现位置

- `patch_mm_opt/csr/qwen_vl_preprocess.cpp`
- `patch_mm_opt/qwen_fused_preprocess.py`
- commit：`efcef42b0`

### 关键实现约束

- CMake `add_dependencies` 确保单目标构建先生成 `.so`；
- `.so` 缺失、非 RGB、超尺寸或 kernel 错误码时回退 HF；
- Worklog 记录 910 host CPU、512×384–1080×1920 实测 6.8–18.3×。

## 4. 多模态 sidecar

### 原理

将图片预处理从请求进程移到独立 sidecar，通过 ZMQ 异步提交和取结果，
避免 P 节点 CPU 与推理争用。

### 实现位置

- `patch_mm_opt/sidecar/service.py`
- `patch_mm_opt/sidecar/client.py`
- `patch_mm_opt/sidecar/worker.py`
- `phase1.py`、`phase2.py`
- commit：`870bfb238`
- 开关：`VLLM_ASCEND_MM_SIDECAR_ENABLED=1`

### 性能证据与限制

Worklog 记录 sidecar 日志和精度对比，但 1114 是否启用不能从 trace 推断；
必须检查部署环境。sidecar 与 worker 必须同版本，服务失败时回退进程内路径。
