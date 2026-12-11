---
name: hongteng
description: 红藤 RSI 推理调优系统的**入口**。只做三件事：准备环境、确认驱动进程在跑、起 run。起跑之后主 Agent 怎么干活（收发 msg、拉 subAgent、转人工干预、铁律）一律看 skills/transaction/main-coordination/SKILL.md，本文件不重复。当用户输入 /hongteng、说"开始跑调优""启动 RSI"时使用。
---

# 红藤 RSI 入口

被 `/hongteng` 调起后，你就是这套系统的主 Agent（邮箱 `mainAgent`）。**本文件只负责把流程跑起来**；跑起来之后的行为规范全部在 [skills/transaction/main-coordination/SKILL.md](../../../skills/transaction/main-coordination/SKILL.md)——**起跑后立刻去读它，再开始主循环**。

## 0. 前置检查：cannbot skills 装没装（开工前跑一次）

SE 的分析、动手、排障都按名字加载 cannbot 技能，**正文装在用户级 skills 目录，不在本仓库**。没装就先让人装，不要带着跑：

```powershell
$skillsRoot = if ($env:RSI_CANNBOT_SKILLS_ROOT) { $env:RSI_CANNBOT_SKILLS_ROOT } else { "$env:USERPROFILE\.zcode\skills" }
$need = 'npu-arch','ops-profiling','ascendc-env-check','ascendc-performance-best-practices','ops-precision-standard',
        'model-infer-runtime-debug','model-infer-kvcache','model-infer-graph-mode','model-infer-precision-debug'
if (-not (Test-Path $skillsRoot)) { "未安装：$skillsRoot 不存在" }
else {
  $miss = @($need | Where-Object { -not (Test-Path "$skillsRoot\$_\SKILL.md") })
  if ($miss) { "缺装：$($miss -join ', ')" } else { "OK（$(@(Get-ChildItem $skillsRoot -Directory).Count) 个技能）" }
}
```

- 输出 `OK` → 继续。
- 输出 `未安装` / `缺装` → **停下来请用户安排安装 cannbot skills**，说清三件事：装到哪（`$skillsRoot`，或把已有副本按 `<技能名>/SKILL.md` + `references/` 拷过来）、装完怎么确认（重跑上面这段）、换了位置就设 `RSI_CANNBOT_SKILLS_ROOT` 指过去。**不要自己下载、拷目录或改路径**；用户说先跑后装，说明"SE 会读不到这些技能"后再继续。
- 引用表（哪个方向用哪个技能）：`skills/knowledge/base-tuning/cannbot-map.md`。

## 1. 环境（每条命令都要）

```powershell
$repo = if ($env:RSI_REPO) { $env:RSI_REPO } else { (Get-Location).Path }   # 仓库根：在仓库根起会话就对；换机器/路径用 RSI_REPO 指定
if (-not (Test-Path "$repo\handlers.json")) { throw "当前目录不是 hongteng 仓库根（没有 handlers.json）：cd 到仓库根，或设 `$env:RSI_REPO" }
$py = "$repo\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }                                # 仓库里没 .venv 就用 PATH 上的 python
$env:PYTHONPATH = "src"
$env:PYTHONIOENCODING = "utf-8"              # 本机控制台 GBK，不设会乱码/解码失败
```

寄存器：[handlers.json](../../../handlers.json) 注册了 `workflow`/`eval`/`compare`/`resource`/`experience` 五个模块。**别用 `pyproject` 里的 `rsi` 入口（它指旧栈），一律 `python -m rsi.flow`。**

## 2. 起跑（先选 workspace，再起 run）

**所有状态都在 workspace 里**（`<workdir>/.rsi/`），代码仓库里不放任何状态；只有共享经验库留在 hongteng（`skills/knowledge/experience-library`）。

1. **先问人拿 workspace**（纯对话，不落盘）：要一个目录路径，新建还是复用已有目录由人定。**不要自己去父目录/兄弟项目里"认"**，也不要替人猜。
2. **目录不存在就建**：`New-Item -ItemType Directory -Force <workdir>`（`start` 要求目录已存在）。
3. **起 run**：
   ```powershell
   & $py -m rsi.flow start --workdir <workdir>      # 可加 --run-id <名字>
   ```
   它在 `<workdir>/.rsi/` 下建 `flow_runs/` 与 `mailbox/`，**直接从 `ALIGN_CONTRACT` 开始**（不再问目录），第一封信投到 `mainAgent` 邮箱。记下输出里的 `run_id`、`stage`、`workdir`。
4. **起驱动进程**（每个 workspace 一个，常驻，**已有就不再起**）：
   ```powershell
   $d = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*rsi.flow drive*' -and $_.CommandLine -like "*$workdir*" }
   if (-not $d) { Start-Process -NoNewWindow $py -ArgumentList '-m','rsi.flow','drive','--workdir',"<workdir>",'--interval','5' }
   ```
   它只干一件事：workflow 邮箱有未读、有实验排队、人评超时时敲一下 `workflow.wake`。**没有它，`eval` 这类 detached 模块的回执回来也不会唤醒流程。**

## 3. 交给协调技能

起跑完成后**不再看本文件**，按 `skills/transaction/main-coordination/SKILL.md` 的「运行循环」继续：收发邮箱消息、按 operation 拉起 subAgent、把人的干预转成 `COMMAND`、收到 `control.stop` 汇报退出。那里的「铁律」对主 Agent 全部生效。

**收发消息一律带根目录**（没有默认值，不给就报错）：

```powershell
& $py readmsg.py mainAgent --root "<workdir>\.rsi\mailbox" --limit 1
& $py ackmsg.py  mainAgent <message_id> --root "<workdir>\.rsi\mailbox"
& $py sendmsg.py --file <envelope.json> --root "<workdir>\.rsi\mailbox"   # --handlers 默认就是仓库根的 handlers.json
```

配套知识（需要时再读，别一次全读）：`skills/knowledge/rsi-messaging`、`rsi-overview`、`module-interfaces`。

## 4. 起跑阶段常见问题

| 现象 | 处理 |
|---|---|
| §0 报 `未安装` / `缺装` | cannbot skills 没装全：停下来请用户安排安装，装好重跑 §0（别自己下载或拷目录） |
| `throw 当前目录不是 hongteng 仓库根` | 没在仓库根起会话：`cd` 到仓库根，或设 `$env:RSI_REPO`，回 §1 |
| `readmsg.py` 输出乱码 / 解码失败 | 没设 `PYTHONIOENCODING=utf-8`，回 §1 重设 |
| `readmsg.py` / `sendmsg.py` 报 "mailbox root is required" | 忘了 `--root <workdir>/.rsi/mailbox`（或设 `$env:RSI_MAILBOX_ROOT`） |
| `start` 报 `--workdir does not exist` | 先建目录再起 run（§2 第 2 步） |
| 回执进死信、报 `unknown run_id` | 用错入口起了旧栈 run；确认用的是 `python -m rsi.flow start --workdir` |
| 邮箱一直空、`eval` 回执回来流程不动 | 驱动进程没起来或已退出，回 §2 第 4 步 |
| 想看整体进度 | `& $py -m rsi.flow status --workdir <workdir> --run-id <run_id>`；异常清单 `& $py -m rsi.flow incidents --workdir <workdir> --run-id <run_id>` |

