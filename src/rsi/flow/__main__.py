"""文件职责：`python -m rsi.flow` 的入口——把命令行交给 flow/handler.py 的 main。

Run `python -m rsi.flow start|status|drive`.
"""

from .handler import main

raise SystemExit(main())
