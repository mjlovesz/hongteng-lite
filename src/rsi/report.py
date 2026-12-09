"""Minimal HTML projection of workflow state and events."""

from __future__ import annotations

import html
import json
from pathlib import Path

from .state import RunState


def render_report(state: RunState, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    events = []
    for raw in state.events:
        payload = raw.get("payload", {})
        events.append(
            "<li><time>"
            + html.escape(raw["created_at"])
            + "</time><strong>"
            + html.escape(payload.get("event_type", "event"))
            + "</strong><pre>"
            + html.escape(json.dumps(payload, ensure_ascii=False, indent=2))
            + "</pre></li>"
        )
    document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>RSI {html.escape(state.run_id)}</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:1000px;margin:32px auto;padding:0 20px;color:#172033;background:#f7f9fc}}
section{{background:white;border:1px solid #dce2ec;border-radius:12px;padding:20px;margin:16px 0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}}.card{{padding:12px;background:#f1f5fa;border-radius:8px}}
pre{{white-space:pre-wrap;word-break:break-word;font-size:12px}}li{{margin:12px 0}}time{{color:#5b6475;margin-right:12px}}
</style></head><body>
<h1>RSI 运行过程</h1>
<section class="grid"><div class="card">状态<br><strong>{state.status.value}</strong></div><div class="card">阶段<br><strong>{state.stage.value}</strong></div><div class="card">循环<br><strong>{state.cycle}</strong></div><div class="card">状态版本<br><strong>{state.state_version}</strong></div></section>
<section><h2>当前上下文</h2><pre>{html.escape(json.dumps(state.context, ensure_ascii=False, indent=2))}</pre></section>
<section><h2>事件时间线</h2><ol>{''.join(events)}</ol></section>
</body></html>"""
    target.write_text(document, encoding="utf-8")
    return target
