"""红藤 Web 观察台：把 `<workdir>/.rsi/` 里已经存在的事实投影成一张能实时看的视图。

职责范围（只管"把事实显示出来"）：
- 管：读账本与邮箱（`facts.py`）、投影成视图模型（`view.py`）、两张状态图（`graph.py`）、
  页面与片段（`pages.py`）、HTTP 与 SSE（`server.py`）。
- 不管：流程怎么走（`engine.py` 那一套）、状态怎么判（各模块）、任何写入。

四条硬边界（`docs/webui-design.md` §3）：
1. 只读两份事实：run 账本（`state.json` + `incidents.jsonl`）与消息总线（`mailbox/<role>/*`）。
2. 不取锁、不写盘、不推进游标——观察台不该成为流程卡顿的新来源。
3. 不 import 写路径：`FlowEngine` / `atomic_write` / 任何模块 handler 都不在这里出现。
4. 不做判断：`verdict` / `decision` / `severity` / `status` 一律转述账本字段。

起服务：

    python -m rsi.flow.ui --workdir <workdir> [--port 8765] [--bind 127.0.0.1]

一期只读：没有任何写接口（`POST /api/command` 返回 403 并说明原因）。
"""

from __future__ import annotations

__all__ = ["facts", "graph", "pages", "server", "view"]
