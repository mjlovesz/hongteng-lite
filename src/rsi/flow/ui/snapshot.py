"""静态快照：给每个 workspace 写一个 `web/` 目录，双击 `index.html` 就能看，不用起端口。

职责范围（只管"把已经渲染好的页面写成文件"）：
- 管：调一遍页面渲染、把 HTML/CSS/原文写到 `<workdir>/web/` 下、相对链接互相串起来。
- 不管：怎么渲染（`pages.py`）、数据从哪来（`facts.py`）。它只是换了个 `Context` 的"链接出口"。

为什么要有它：观察台平时靠 `http.server` 活着，但复盘/交接/离线看的时候没人愿意守着一个端口，
也怕端口被占。快照版把同一套投影落成静态站：
- 链接全是相对文件名（`index.html` / `experiments--exp12.html` / `reports--cycles…md.html`）；
- 没有 SSE、没有接口调用，断网也能开；
- 原文另存到 `raw/`（契约、每份报告、每条经验的可粘贴文本、每个评审包）。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from . import facts, pages, server

# 主页面：key -> 文件名
MAIN_PAGES: tuple[tuple[str, str], ...] = (
    ("overview", "index.html"),
    ("contract", "contract.html"),
    ("chain", "chain.html"),
    ("state", "state.html"),
    ("waits", "waits.html"),
    ("experiments", "experiments.html"),
    ("reports", "reports.html"),
    ("experience", "experience.html"),
    ("incidents", "incidents.html"),
    ("bus", "bus.html"),
)


def slug(text: str) -> str:
    """把文档 id / 实验号变成安全的文件名（`cycles/round_2/a.md` -> `cycles-round_2-a`）。"""
    keep = [char if char.isalnum() or char in "-_." else "-" for char in str(text)]
    cleaned = "".join(keep).strip("-")
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return cleaned or "x"


class SnapshotContext(server.Context):
    """把"链接出口"改成相对文件；其余投影与在线版完全一样。"""

    @property
    def static_mode(self) -> bool:
        return True

    def url(self, key: str) -> str:
        if key == "overview":
            return "index.html"
        if key == "steps":
            return "steps.html"
        if key == "about":
            return "about.html"
        if key == "raw":
            return "raw/state.json"
        return f"{key}.html"

    def doc_link(self, doc: dict[str, Any]) -> str:
        return f"reports--{slug(doc['id'])}.html"

    def exp_link(self, exp_id: str) -> str:
        return f"experiments--{slug(exp_id)}.html"

    def report_url(self, doc_id: str) -> str:
        return f"raw/report--{slug(doc_id)}.txt"

    def experience_text_url(self, experience_id: str) -> str:
        return f"raw/experience--{slug(experience_id)}.md"

    def review_url(self, review_id: str) -> str:
        return f"raw/review--{slug(review_id)}.json"

    def contract_url(self) -> str:
        return "raw/contract.yaml"


def _page_builders() -> dict[str, Any]:
    return {
        "overview": pages.overview,
        "contract": pages.contract_page,
        "chain": pages.chain,
        "state": pages.state_page,
        "waits": pages.waits,
        "experiments": pages.experiments_page,
        "reports": pages.reports_page,
        "experience": pages.experiences_page,
        "incidents": pages.incidents,
        "bus": pages.bus,
    }


def write_snapshot(
    workspace: facts.Workspace,
    run_id: str,
    out_dir: str | Path,
    *,
    extra_pages: bool = True,
) -> dict[str, Any]:
    """写出一个静态站；返回写了几页、几份原文、输出目录。"""
    out = Path(out_dir)
    raw = out / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    shutil.copy(Path(__file__).resolve().parent / "static" / "style.css", out / "style.css")

    ctx = SnapshotContext(workspace=workspace, run_id=run_id)
    builders = _page_builders()
    written: list[str] = []
    for key, filename in MAIN_PAGES:
        (out / filename).write_text(builders[key](ctx), encoding="utf-8")
        written.append(filename)

    # 与 run 无关的两页（定义 / 说明）
    (out / "steps.html").write_text(pages.steps_page(ctx), encoding="utf-8")
    (out / "about.html").write_text(pages.about(ctx), encoding="utf-8")
    written.extend(["steps.html", "about.html"])

    if extra_pages:
        # 每台实验一页、每份文档一页：快照里没法用 ?exp= / ?doc=，就把选区做成文件
        for row in ctx.experiments:
            sub = ctx.with_query(exp=row["exp_id"])
            filename = f"experiments--{slug(row['exp_id'])}.html"
            (out / filename).write_text(pages.experiments_page(sub), encoding="utf-8")
            written.append(filename)
        for doc in ctx.reports:
            sub = ctx.with_query(doc=doc["id"])
            filename = f"reports--{slug(doc['id'])}.html"
            (out / filename).write_text(pages.reports_page(sub), encoding="utf-8")
            written.append(filename)

    # 原文：契约、每份报告、每条经验的可粘贴文本、每个评审包、账本
    if ctx.contract_text:
        (raw / "contract.yaml").write_text(ctx.contract_text, encoding="utf-8")
    for doc in ctx.reports:
        try:
            text = workspace.read_report(doc["id"])
        except facts.FactsError:
            continue
        (raw / f"report--{slug(doc['id'])}.txt").write_text(text, encoding="utf-8")
    for row in ctx.experiences:
        (raw / f"experience--{slug(row['id'])}.md").write_text(
            pages.view.experience_text(row), encoding="utf-8"
        )
    for review_id, package in workspace.review_packages().items():
        import json as _json

        (raw / f"review--{slug(review_id)}.json").write_text(
            _json.dumps(package, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    state_text = (workspace.run_dir(run_id) / "state.json")
    if state_text.exists():
        shutil.copy(state_text, raw / "state.json")

    files = sum(1 for item in out.rglob("*") if item.is_file())
    return {
        "out": str(out),
        "index": str(out / "index.html"),
        "pages": len(written),
        "files": files,
        "raw_files": len([item for item in raw.rglob("*") if item.is_file()]),
    }


__all__ = ["MAIN_PAGES", "SnapshotContext", "slug", "write_snapshot"]
