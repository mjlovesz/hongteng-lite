# 版本配套与镜像命名

> 本文件记录调研时（2026-12）的基线版本。**每次部署前必须按 online-search-guide.md 联网确认最新版本**，不要把这里的版本号当成永久事实。

## 基线版本配套表（vLLM Ascend 官方文档）

验证过的一套完整兼容组合：

| 组件 | 版本 |
|---|---|
| Python | 3.12（官方要求 >=3.10,<3.13） |
| vLLM | 0.34.0 |
| vLLM Ascend | 0.34.0rc1 |
| CANN Toolkit + Ops | 9.3.0_20261128161700 |
| NNAL | 9.3.0 |
| PyTorch | 2.10.0 |
| TorchNPU | 2.10.0.post7 |
| Ascend HDK（A2/A3/300I Duo/200I Pro） | 26.2.RC1 |
| Ascend HDK（Atlas 850E / 650E） | 25.6.RC3.1 |
| Triton Ascend（A2/A3/950DT） | 3.6.0.post2 |
| FLA NPU（A2/A3/950DT） | 26.11.0.dev20261126 |
| mooncake-transfer-engine-npu | 0.3.14.post1 |
| memfabric-hybrid / memcache-hybrid | 1.3.1 |

**关键规则**：这是一套整体验证过的组合，不要混用不同 release 的组件。宿主机固件/驱动较旧时，按兼容矩阵回退到对应版本组合，而不是强行用最新版。

## 官方 Docker 镜像

镜像前缀：`quay.io/ascend/vllm-ascend:<TAG>`

Tag 命名规则：`v<版本>[-a3|-a2|-310p|-a5][-openeuler]`
- 无后缀 = Atlas A2，Ubuntu
- `-a3` = Atlas A3，Ubuntu
- `-310p` = Atlas 300I Duo / Atlas 200I Pro，Ubuntu
- `-a5` = 950DT Products，Ubuntu
- `-openeuler` = 对应硬件的 openEuler 版本

基线版本 0.34.0rc1 的完整 tag 列表：

| Tag | 硬件 | OS |
|---|---|---|
| `v0.34.0rc1` | Atlas A2 | Ubuntu |
| `v0.34.0rc1-openeuler` | Atlas A2 | openEuler |
| `v0.34.0rc1-a3` | Atlas A3 | Ubuntu |
| `v0.34.0rc1-a3-openeuler` | Atlas A3 | openEuler |
| `v0.34.0rc1-310p` | Atlas 300I Duo / 200I Pro | Ubuntu |
| `v0.34.0rc1-310p-openeuler` | Atlas 300I Duo / 200I Pro | openEuler |
| `v0.34.0rc1-a5` | 950DT | Ubuntu |
| `v0.34.0rc1-a5-openeuler` | 950DT | openEuler |

历史版本参考：v0.18.0-a3（配套 vLLM 0.18.0 / torch-npu 2.9.0.post2 / CANN 9.0.0，面向 A3）、v0.23.0（配套 CANN 9.1.0 / torch-npu 2.10.0.post4）、v0.30.0（社区 PD 分离实践中使用）。

## 镜像加速

下载慢时替换 registry 前缀，**保留完整 tag**：

```bash
m.daocloud.io/quay.io/ascend/vllm-ascend:$TAG
quay.nju.edu.cn/ascend/vllm-ascend:$TAG
```

示例：

```bash
TAG=v0.34.0rc1-a3
docker pull m.daocloud.io/quay.io/ascend/vllm-ascend:$TAG
```

## 选型决策

1. 从 `npu-smi info` 确认硬件型号 → 选 tag 后缀。
2. 从 `/etc/os-release` 确认 OS → 决定是否加 `-openeuler`。
3. 从宿主机驱动版本 → 按配套矩阵确认 CANN 版本，进而确认 vllm-ascend 版本。
4. 生产环境：固定到 digest，并把 P/D/Router 版本写入发布记录，滚动更新时不得混用不同 revision。
