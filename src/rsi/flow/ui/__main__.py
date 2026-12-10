"""`python -m rsi.flow.ui --workdir <workdir> [--port 8765] [--bind 127.0.0.1]`

只读观察台的入口。状态全在 `<workdir>/.rsi/` 下，所以 `--workdir` 必填；
`--handlers` 只用来显示"哪个角色由谁处理、多久超时"，不影响任何行为。
"""

from __future__ import annotations

import argparse
import sys

from .server import serve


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
    parser.add_argument("--verbose", action="store_true", help="打印每条请求（默认安静）")
    args = parser.parse_args(argv)

    try:
        serve(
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
