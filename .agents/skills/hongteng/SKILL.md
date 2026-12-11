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

5. **起自检定时器**（每个 run 一个，**20 分钟一次**，已有就不再建）：它按时把你叫醒，确认**你自己还在正常工作**，并在流程长时间没进展时逼你深挖。先 `schedule_list` 看有没有 `红藤自检 <run_id>`，没有再 `schedule_create`：

   - `title`：`红藤自检 <run_id>`
   - `target`：`this_session`（叫醒的就是你）
   - `rrule`（`DTSTART` 换成起跑时的本地时间，往后取整到 20 分钟）：
     ```text
     DTSTART;TZID=Asia/Shanghai:20261211T094000
     RRULE:FREQ=MINUTELY;INTERVAL=20
     ```
   - `prompt`：
     ```text
     红藤自检（<run_id>，每 20 分钟）。按 hongteng 技能 §5「自检清单」跑一遍：先确认你自己还在正常工作，再看进展水位——超过 1 小时没动就深入分析。只自检与恢复，不判定、不推进阶段；没异常就回一句"自检正常"结束。
     ```
   - 收到 `control.stop` 时用 `schedule_edit action=delete` 把它删掉。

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

## 5. 自检清单（定时器叫醒时按这个跑，每 20 分钟）

**只看"我自己还在不在正常工作"和"流程有没有进展"，不判定、不推进阶段**；除了下面三个恢复动作，其余只观察、必要时告诉用户。

1. **心跳：我这段掉线过吗**（先做）：

   ```powershell
   $hb   = "<workdir>\.rsi\mainAgent_heartbeat.json"
   $now  = Get-Date
   $prev = if (Test-Path $hb) { Get-Content $hb -Raw | ConvertFrom-Json } else { $null }
   if ($prev) {
     $gap = [math]::Round(($now - [datetime]$prev.at).TotalMinutes)
     "上次心跳 $($prev.at)（间隔 $gap 分钟）"
     if ($gap -gt 40) { "⚠ 主 Agent 这段掉线/被阻塞过约 $gap 分钟" }
   }
   ```

   间隔 > 40 分钟（2×20）就是**断过**：把断的时长、以及这段时间该处理而没处理的（邮箱未读、在途任务该回的回执）补起来，并告诉用户断了多久。

2. **我还在正常工作吗**（三项都要过）：

   - 驱动进程在 → 不在按 §2 第 4 步起一个；
   - 邮箱没有积压：`& $py readmsg.py mainAgent --root "<workdir>\.rsi\mailbox" --limit 1`（默认 peek，不推进游标）→ 有就按 main-coordination 的「运行循环」处理完再继续自检；
   - 在途表与邮箱对得上（该回的回执都回了、该 ack 的都 ack 了）→ 对不上先补齐。

3. **进展水位**（核心判据）：`state.json` 的写时间 + 大小就是水位，变了就是有进展。**这段单独跑也行**（`$hb` / `$now` 自己定义），跑完心跳和水位都更新了：

   ```powershell
   $hb    = "<workdir>\.rsi\mainAgent_heartbeat.json"
   $now   = Get-Date
   $st    = Get-Item "<workdir>\.rsi\flow_runs\<run_id>\state.json"
   $sig   = "{0}|{1}" -f $st.LastWriteTimeUtc.Ticks, $st.Length
   $prev  = if (Test-Path $hb) { Get-Content $hb -Raw | ConvertFrom-Json } else { $null }
   $since = if ($prev -and $prev.sig -eq $sig -and $prev.since) { [datetime]$prev.since } else { $now }
   @{ at = $now.ToString('o'); sig = $sig; since = $since.ToString('o') } | ConvertTo-Json | Set-Content $hb -Encoding utf8
   "水位 $sig，已 $([math]::Round(($now - $since).TotalMinutes)) 分钟没动"
   ```

   - **不到 60 分钟**：正常，回一句"自检正常"就结束。
   - **到 60 分钟还没动 → 深入分析**（不要只报"卡住了"，要给出判断）：
     1. `python -m rsi.flow status --workdir <workdir> --run-id <run_id>`：stage / state_version / 未处理事故；
     2. `python -m rsi.flow incidents --workdir <workdir> --run-id <run_id> --all` 和 `repair list`：有没有新事故、是不是已经在修；
     3. 等待簿：`python -m rsi.flow repair state get --workdir <workdir> --run-id <run_id> --path waits` —— 有没有已过期的等待、等的是哪条消息、哪个邮箱；
     4. 那些邮箱的 `dead_letter.jsonl` / `attempts.json` / `handler.log` 尾部，以及实验目录还在不在写（**长实验在跑 ≠ 卡死**）；
     5. **先分清"正常长跑"还是"卡死"**：还在出日志/涨产物 → 只报告"在跑，卡在哪个实验的哪一步"，结束；确实卡住 → 按 main-coordination §6.5 判断要不要转 `repair-flow`，并把三件事说给用户：出了什么事、影响、要不要人做什么。

