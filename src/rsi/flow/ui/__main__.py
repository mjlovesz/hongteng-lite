"""`python -m rsi.flow.ui --workdir <workdir> [--port 8765] [--bind 127.0.0.1]`

只读观察台的入口。两种跑法：
- 默认：起一个本地服务（SSE 实时刷新），`--enable-control` 才放开经验裁决；
- `--snapshot`：把同样的页面写成静态站到 `<workdir>/web`（或 `--out`），**双击 index.html 就能看**，
  不用端口、不用联网。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import facts, server, snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m rsi.flow.ui",
        description="只读观察台：把 <workdir>/.rsi/ 的事实投影成网页（不写账本、不取锁、不发命令）",
    )
    parser.add_argument("--workdir", required=True, help="workspace 目录；run 的全部状态在 <workdir>/.rsi/ 下")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument(
        "--bind",
        default="127.0.0.1",
        help="监听地址（默认只绑 127.0.0.1；改成 0.0.0.0 等于把这个 workspace 的内部细节暴露到网络上，没有鉴权）",
    )
    parser.add_argument("--handlers", help="handlers.json 路径（只用于显示注册信息，默认仓库根那份）")
    parser.add_argument(
        "--enable-control",
        action="store_true",
        help="打开控制面：页面上可以发 experience.review / incident.ack / run.stop / experiments.abort（每条都要二次确认）",
    )
    parser.add_argument(
        "--snapshot",
        action="store_true",
        help="不起服务，直接生成静态站（默认写 <workdir>/web，双击 index.html 就能看）",
    )
    parser.add_argument("--out", help="快照输出目录（默认 <workdir>/web）")
    parser.add_argument("--run", dest="run_id", help="只看/只导出这个 run（默认取最新的那个）")
    parser.add_argument(
        "--watch",
        action="store_true",
        help="配合 --snapshot：常驻盯着 run，阶段/轮次/实验数变了就重写一遍静态站（默认 60 秒看一次）",
    )
    parser.add_argument("--interval", type=float, default=60.0, help="--watch 的轮询间隔秒数（默认 60）")
    parser.add_argument("--verbose", action="store_true", help="打印每条请求（默认安静）")
    args = parser.parse_args(argv)

    try:
        if args.snapshot:
            workspace = facts.Workspace.open(args.workdir, handlers_file=args.handlers)
            runs = workspace.run_ids()
            if not runs:
                print(f"[rsi-webui] 这个 workspace 里还没有 run：{workspace.runs_root}", file=sys.stderr)
                return 1
            run_id = args.run_id or runs[-1]
            if run_id not in runs:
                print(f"[rsi-webui] 没有这个 run：{run_id}（有的：{', '.join(runs)}）", file=sys.stderr)
                return 1
            out = Path(args.out) if args.out else Path(workspace.root) / "web"
            if args.watch:
                print(f"[rsi-webui] 常驻快照：{out}　每 {args.interval:g}s 检查一次（Ctrl-C 退出）", flush=True)
                snapshot.watch_and_write(workspace, run_id, out, interval=args.interval, log=print)
                return 0
            result = snapshot.write_snapshot(workspace, run_id, out)
            print(json.dumps({"ok": True, "run_id": run_id, **result}, ensure_ascii=False, indent=2))
            return 0
        server.serve(
            workdir=args.workdir,
            port=args.port,
            bind=args.bind,
            handlers_file=args.handlers,
            verbose=args.verbose,
            enable_control=args.enable_control,
        )
    except KeyboardInterrupt:
        return 0
    except Exception as error:  # noqa: BLE001 - 起不来就说清原因，不要甩栈
        print(f"[rsi-webui] 起不来：{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
