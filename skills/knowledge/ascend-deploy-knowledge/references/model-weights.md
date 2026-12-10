# 模型权重获取

## 决策原则：用户权重优先

1. **用户提供权重路径** → 直接使用，验证完整性与量化格式后部署，**不下载、不覆盖**。
2. **用户未提供或明确不提供** → 自动联网检索并下载，按下述渠道优先级选择。
3. 不要在用户已给权重时重新下载；不要在用户未给权重时停下来等待询问下载渠道，直接按优先级下载并告知用户所选渠道。

## 渠道选择（仅用户未提供权重时使用）

| 渠道 | 适用场景 | 关键配置 |
|---|---|---|
| ModelScope | 国内网络，模型最全 | `export VLLM_USE_MODELSCOPE=True`，模型名用 ModelScope 格式 |
| 华为开源镜像仓 | 昇腾适配/量化模型 | 下载后解压到节点本地路径，如 `/models/` |
| HuggingFace / 镜像站 | 海外原版模型 | 设置 `HF_ENDPOINT` 指向可达镜像 |
| 本地已有权重 | 用户已下载 | 确认路径在所有节点一致 |

## 权重准备检查

```bash
# 完整性：至少包含 config.json、tokenizer 文件、权重分片
ls -lh /models/<MODEL_NAME>/

# 量化模型需确认量化描述文件存在
cat /models/<MODEL_NAME>/config.json | grep -i quant
```

- 权重与 tokenizer 必须完整、版本匹配。
- 量化格式必须与启动参数 `--quantization` 取值一致：昇腾 w8a8 常用 `--quantization ascend`。
- PD 分离的 P 和 D 两端必须使用**同一个模型权重**，且 KV layout、block size、量化配置一致，否则 KV 传过去也无法解码。

## 分发到多节点

- 优先用共享存储（NFS/Ceph）挂载到相同路径，避免重复下载。
- 无共享存储时用 `scp`/`rsync` 分发，校验各节点权重目录的 MD5 一致：

```bash
md5sum /models/<MODEL_NAME>/*.safetensors | head -5
```

- 平台化部署（K8s / ModelServing）可用 ConfigMap 定义 P/D 启动脚本，引用共享路径（参见华为云 ModelServing + Mooncake 最佳实践）。

## 缓存路径

容器内默认 `/root/.cache`，部署时把宿主机缓存目录挂载进去：

```bash
-v "$MODEL_CACHE:/root/.cache"
```

这样多次启动不必重新下载。
