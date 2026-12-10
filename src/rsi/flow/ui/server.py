"""HTTP 与 SSE：一个 workspace 一个观察台，默认只绑 `127.0.0.1`。

职责范围（只管"请求进来 → 找页面 → 写回去"）：
- 管：路由（页面 / 片段 / JSON 接口 / SSE / 静态文件）、请求参数校验、错误码、把事实读出来装进 `Context`。
- 不管：显示成什么样（`pages.py`）、怎么投影（`view.py`）、磁盘怎么读（`facts.py`）。

只读是硬约束：一期没有任何写接口。`POST /api/command` 直接 403 并说明原因——要停 run / 确认事故
走 `<workdir>` 的 msg 命令，不从这里点。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from ...messages import ProtocolError, validate_role_name
from .. import steps as steps_mod
from . import control, evolve_pages, facts, graph as graph_mod, mdlite, pages, view

# 页面名 -> 渲染函数（顺序即"哪些路径是页面"）。
PAGES = {
    "": pages.overview,
    "chain": pages.chain,
    "state": pages.state_page,
    "waits": pages.waits,
    "experiments": pages.experiments_page,
    "experience": pages.experiences_page,
    "reports": pages.reports_page,
    "contract": pages.contract_page,
    "incidents": pages.incidents,
    "bus": pages.bus,
    # 元层：L7 决策证据与自进化扫描结果（只读，见 `ui/evolve_pages.py`）。
    "evidence": evolve_pages.evidence_page,
    "evolve": evolve_pages.evolve_page,
}

# 片段名 -> 渲染函数（SSE 只换这几块）。
FRAGMENTS = {
    "summary": pages.frag_summary,
    "waits": pages.frag_waits,
    "incidents": pages.frag_incidents,
    "chain": pages.frag_chain,
    "experiments": pages.frag_experiments,
    "experiment-detail": pages.frag_experiment_detail,
    "experience": pages.frag_experience,
}

# 与 `common.safe_id` 同规则：id 会变成文件名，所以不许有分隔符与上跳。
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

STATIC_FILES = {"style.css": "text/css; charset=utf-8", "app.js": "application/javascript; charset=utf-8"}

SSE_TICK_SECONDS = 1.0
SSE_HEARTBEAT_SECONDS = 15.0

# 交互链要把全部信封排序、配对、造行——真实 run 有几千条消息时这一次要接近 1 秒。
# 但页面只要最近 300 条，所以按"邮箱条数 + 账本更新时间"做一代缓存：没新消息就复用上一次的结果。
CHAIN_CACHE_LIMIT = 300
_CHAIN_CACHE: dict[tuple[str, str], tuple[tuple[Any, ...], list[dict[str, Any]]]] = {}

# 这些缓存项取决于"选区"（哪台实验 / 哪份文档），换选区时要重算。
_QUERY_DEPENDENT = frozenset({"exp_selected", "report_selected", "report_doc"})


class HttpError(Exception):
    """带状态码的失败：由 handler 统一变成 `{"ok":false,...}` 或纯文本说明。"""

    def __init__(self, status: int, message: str, code: str = "bad_request") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


# ----------------------------------------------------------------------
# 一次请求的全部输入
# ----------------------------------------------------------------------


@dataclass(slots=True)
class Context:
    """一次请求要用到的全部数据。惰性读盘：只有用到才读，读完就留在这次请求里。"""

    workspace: facts.Workspace
    run_id: str | None = None
    selected_exp: str | None = None
    query: dict[str, list[str]] = field(default_factory=dict)
    control_enabled: bool = False
    _cache: dict[str, Any] = field(default_factory=dict)

    # ---------------------------------------------------------------- 基础

    def _get(self, key: str, build: Any) -> Any:
        if key not in self._cache:
            self._cache[key] = build()
        return self._cache[key]

    @property
    def runs(self) -> list[str]:
        """同一个 workspace 里的全部 run（真实项目里会不止一个：重启 run 很常见）。"""
        return self._get("runs", self.workspace.run_ids)

    def _query_first(self, key: str) -> str | None:
        values = self.query.get(key) or []
        return values[0] if values else None

    @property
    def show_all_waits(self) -> bool:
        return (self._query_first("all") or "") in ("1", "true", "yes")

    @property
    def state(self) -> dict[str, Any] | None:
        return self._get("state", lambda: self._load_state()[0])

    @property
    def state_error(self) -> str | None:
        return self._get("state_error", lambda: self._load_state()[1])

    def _load_state(self) -> tuple[dict[str, Any] | None, str | None]:
        if not self.run_id:
            return None, "no run"
        return self.workspace.read_state(self.run_id)

    @property
    def incidents(self) -> list[dict[str, Any]]:
        return self._get("incidents", lambda: self.workspace.read_incidents(self.run_id) if self.run_id else [])

    @property
    def repairs(self) -> list[dict[str, Any]]:
        """本 run 的修复账本（修复了什么、在哪个分支）。"""
        return self._get("repairs", lambda: self.workspace.read_repairs(self.run_id) if self.run_id else [])

    @property
    def messages(self) -> list[dict[str, Any]]:
        return self._get("messages", lambda: facts.iter_envelopes(self.workspace))

    @property
    def worker_incidents(self) -> list[dict[str, Any]]:
        return self._get("worker_incidents", self.workspace.worker_incidents)

    # ------------------------------------------------------------ 投影结果

    @property
    def head(self) -> dict[str, Any]:
        return self._get("head", lambda: view.run_head(self.state or {}, now=time.time()))

    @property
    def kpis(self) -> list[dict[str, Any]]:
        return self._get("kpis", lambda: view.run_kpis(self.state or {}, incidents=self.incidents))

    @property
    def metric_cards(self) -> list[dict[str, Any]]:
        """首页 KPI：当前最优 vs 基线（数字照抄账本，差值是相减）。"""
        return self._get("metric_cards", lambda: view.metric_board(self.state or {}))

    @property
    def series(self) -> dict[str, Any]:
        """首页两张图的序列（每个实验一个点）。"""
        return self._get("series", lambda: view.metric_series(self.state or {}))

    @property
    def track(self) -> list[dict[str, Any]]:
        if not self.run_id:
            return []
        return self._get(
            "track",
            lambda: view.stage_track(self.state or {}, self.incidents, self.waits),
        )

    @property
    def waits(self) -> list[dict[str, Any]]:
        return self._get("waits", lambda: view.wait_rows(self.state or {}))

    @property
    def waiting(self) -> dict[str, Any]:
        return self._get("waiting", lambda: view.waiting_summary(self.state or {}))

    @property
    def experiments(self) -> list[dict[str, Any]]:
        return self._get("experiments", lambda: view.experiment_rows(self.state or {}))

    @property
    def groups(self) -> list[dict[str, Any]]:
        return self._get("groups", lambda: view.incident_groups(self.state or {}, self.incidents))

    @property
    def unacked_incidents(self) -> int:
        return self._get(
            "unacked", lambda: len(view.incident_rows(self.state or {}, self.incidents, include_acked=False))
        )

    @property
    def streaks(self) -> dict[str, Any]:
        state = self.state or {}
        streaks = state.get("failure_streaks")
        return dict(streaks) if isinstance(streaks, dict) else {}

    @property
    def bus(self) -> list[dict[str, Any]]:
        def build() -> list[dict[str, Any]]:
            roles = self.workspace.roles()
            return view.bus_rows(
                self.state or {},
                roles=roles,
                inbox={role: self.workspace.read_inbox(role) for role in roles},
                cursors={role: self.workspace.read_cursor(role) for role in roles},
                attempts={role: self.workspace.read_attempts(role) for role in roles},
                dead_letters={role: self.workspace.read_dead_letters(role) for role in roles},
                registered=self.workspace.registered(),
                log_tails={role: self.workspace.tail_log(role, 120) for role in roles},
            )

        return self._get("bus", build)

    @property
    def state_size(self) -> dict[str, Any]:
        return self._get("state_size", lambda: view.state_size(self.state or {}))

    @property
    def artifacts(self) -> list[dict[str, Any]]:
        return self._get("artifacts", lambda: self.workspace.artifact_dirs(self.run_id or "", self.state))

    @property
    def steps_export(self) -> dict[str, Any]:
        return self._get("steps", steps_mod.export)

    # -------------------------------------------------------------- 经验

    @property
    def experience_entries(self) -> list[dict[str, Any]]:
        """经验条目的原始 fact（front matter + 正文）。"""
        return self._get("experience_entries", self.workspace.experiences)

    @property
    def experiences(self) -> list[dict[str, Any]]:
        """经验条目的投影（页面直接用这个）。"""
        return self._get(
            "experiences",
            lambda: view.experience_rows(
                self.experience_entries, citations=self.workspace.experience_events("citations")
            ),
        )

    @property
    def review_windows(self) -> dict[str, Any]:
        state = self.state or {}
        windows = state.get("experience_reviews")
        return dict(windows) if isinstance(windows, dict) else {}

    @property
    def reviews(self) -> list[dict[str, Any]]:
        return self._get(
            "reviews",
            lambda: view.review_rows(self.review_windows, self.workspace.review_packages()),
        )

    @property
    def experience_summary(self) -> dict[str, Any]:
        return self._get(
            "experience_summary",
            lambda: view.experience_summary(
                self.experiences, retrievals=self.workspace.experience_events("retrievals")
            ),
        )

    @property
    def citation_rows(self) -> list[dict[str, Any]]:
        return self._get("citations", lambda: view.event_rows(self.workspace.experience_events("citations")))

    @property
    def retrieval_rows(self) -> list[dict[str, Any]]:
        return self._get("retrievals", lambda: view.event_rows(self.workspace.experience_events("retrievals")))

    def review_url(self, review_id: str) -> str:
        return f"/api/run/{self.run_id}/review/{review_id}.json"

    def doc_link(self, doc: dict[str, Any]) -> str:
        """文档清单里一条的链接（静态快照模式会改成 `reports--<slug>.html`）。"""
        return f'{self.url("reports")}?doc={doc["id"]}'

    def exp_link(self, exp_id: str) -> str:
        """实验表一行的链接（静态快照模式会改成 `experiments--<exp>.html`）。"""
        return f'{self.url("experiments")}?exp={exp_id}'

    @property
    def static_mode(self) -> bool:
        """静态快照：没有端口、没有 SSE，链接全是相对文件。"""
        return False

    def with_query(self, **query: str) -> "Context":
        """同一个 run 的另一个"选区"（换一台实验 / 换一份文档），复用已经读好的重活。"""
        clone = type(self)(
            workspace=self.workspace,
            run_id=self.run_id,
            selected_exp=query.get("exp", self.selected_exp),
            query={key: [value] for key, value in query.items()},
            control_enabled=self.control_enabled,
        )
        for key, value in self._cache.items():
            if key in _QUERY_DEPENDENT:
                continue
            clone._cache[key] = value
        return clone

    # -------------------------------------------------------------- 文档

    @property
    def reports(self) -> list[dict[str, Any]]:
        """SE 分析报告 / prof 摘要 / 实验卡 / RESULT.md 的清单（服务端自己扫，只认四种模式）。

        报告类的标题直接取文件里的一级标题——"第 1 轮分析报告"和"第 2 轮复盘报告"是两种东西，
        按文件名猜会看不出来。基线那本用账本 `baseline.result_md` 标出来。
        """
        state = self.state or {}

        def build() -> list[dict[str, Any]]:
            rows = self.workspace.report_files()
            for row in rows:
                if row["kind"] in ("report", "prof"):
                    try:
                        text = self.workspace.read_report(row["id"])
                    except facts.FactsError:
                        text = ""
                    row["heading"] = view.first_heading(text)
            baseline = state.get("baseline")
            ledger = state.get("analysis_report")
            return view.report_rows(
                rows,
                ledger_report=str(ledger) if isinstance(ledger, str) else None,
                baseline_result=str(baseline.get("result_md") or "") if isinstance(baseline, dict) else None,
            )

        return self._get("reports", build)

    @property
    def report_selected(self) -> dict[str, Any] | None:
        docs = self.reports
        wanted = self._query_first("doc")
        if wanted:
            match = next((item for item in docs if item["id"] == wanted), None)
            if match is not None:
                return match
        for item in docs:
            if item["current"]:
                return item
        for item in docs:
            if item["kind"] == "report":
                return item
        return docs[0] if docs else None

    @property
    def report_doc(self) -> dict[str, Any] | None:
        """选中的文档 + 渲染好的 HTML（读不到就返回 None，页面会说明）。"""
        selected = self.report_selected
        if selected is None:
            return None
        try:
            text = self.workspace.read_report(selected["id"])
        except facts.FactsError:
            return None
        return {**selected, "text": text, "html": mdlite.render(text)}

    def report_url(self, doc_id: str) -> str:
        return f"/api/run/{self.run_id}/report?doc={doc_id}"

    # -------------------------------------------------------------- 契约

    @property
    def contract(self) -> dict[str, Any]:
        state = self.state or {}
        data = state.get("contract")
        return data if isinstance(data, dict) else {}

    @property
    def contract_text(self) -> str:
        """`contract.yaml` 原文（路径由账本 `contract_path` 给，必须落在 workdir 里）。"""
        state = self.state or {}
        raw = state.get("contract_path")
        if not isinstance(raw, str) or not raw:
            return ""
        path = Path(raw)
        try:
            path.resolve().relative_to(self.workspace.root)
        except (OSError, ValueError):
            return ""
        try:
            return facts.read_bytes_quickly(path).decode("utf-8", "replace")
        except OSError:
            return ""

    def contract_url(self) -> str:
        return f"/api/run/{self.run_id}/contract"

    def experience_text_url(self, experience_id: str) -> str:
        """一条经验的纯文本（`text/plain`），拷不出来时可以直接开这个链接全选。"""
        return f"/r/{self.run_id}/experience/{experience_id}.txt"

    @property
    def shared_library_root(self) -> str:
        """共享经验库在哪（评审包里写着；没有包就说空，不猜路径）。"""
        for row in self.reviews:
            root = (row.get("library") or {}).get("root")
            if isinstance(root, str) and root:
                return root
        return ""

    # ------------------------------------------------------------ 计算入口

    def chain(self, *, limit: int = 300) -> list[dict[str, Any]]:
        key = (str(self.workspace.root), str(self.run_id))
        version = self._chain_version()
        cached = _CHAIN_CACHE.get(key)
        if cached is not None and cached[0] == version:
            return cached[1][-limit:] if limit < len(cached[1]) else list(cached[1])
        rows = view.chain_items(self.state or {}, self.messages, limit=CHAIN_CACHE_LIMIT)
        if len(_CHAIN_CACHE) > 8:  # 观察台一般只看一两个 run，别让它无限长
            _CHAIN_CACHE.pop(next(iter(_CHAIN_CACHE)))
        _CHAIN_CACHE[key] = (version, rows)
        return rows[-limit:] if limit < len(rows) else list(rows)

    def _chain_version(self) -> tuple[Any, ...]:
        """这一代链的"版本"：每个角色邮箱有多少条 + 账本更新时间（等待状态也会改变配对结论）。"""
        state = self.state or {}
        counts = tuple((role, len(self.workspace.read_inbox(role))) for role in self.workspace.roles())
        return (state.get("updated_at"), counts)

    def graph(self, kind: str, *, current: str | None = None) -> graph_mod.Graph:
        """两张图：run 的"走过"来自阶段轨；实验的"走过"来自这个实验自己留下的 step 痕迹。"""
        if kind == graph_mod.RUN:
            visited = [item["name"] for item in self.track if item["visited"]]
        else:
            exp_id = self.selected_exp or (self.experiments[0]["exp_id"] if self.experiments else None)
            visited = self.exp_steps(exp_id)
            if current is None:
                current = self.exp_step(exp_id)
        show_alt = (self._query_first("edges") or "") == "all"
        return graph_mod.build(
            kind,
            current=current if current is not None else self.head.get("stage"),
            visited=visited,
            show_alt=show_alt,
        )

    def exp_steps(self, exp_id: str | None) -> list[str]:
        """这台实验"走过哪些步骤"的痕迹：等待簿里它名下的 `step` + 事故里的 `step` + 它当前步骤。

        账本不存实验的步骤历史，但每一步都留下过一条等待（`waits[].step` 在等待结束后仍然保留），
        所以这是实证，不是按顺序猜。
        """
        if not exp_id:
            return []
        steps: set[str] = set()
        for wait in (self.state or {}).get("waits", {}).values():
            if isinstance(wait, dict) and str(wait.get("owner") or "") == exp_id:
                step = str(wait.get("step") or "")
                if step:
                    steps.add(step)
        for incident in self.incidents:
            if str(incident.get("exp_id") or "") == exp_id:
                step = str(incident.get("step") or "")
                if step:
                    steps.add(step)
        current = self.exp_step(exp_id)
        if current:
            steps.add(current)
        # 按状态类的声明顺序排，读起来就是一条流水线（而不是字母序）
        order = {
            name: index
            for index, name in enumerate(graph_mod.machine_for(graph_mod.EXPERIMENT).states)
        }
        return sorted(steps, key=lambda item: order.get(item, 99))

    def exp_step(self, exp_id: str | None) -> str | None:
        if not exp_id:
            return None
        for item in self.experiments:
            if item["exp_id"] == exp_id:
                return item["step"]
        return None

    @property
    def exp_selected(self) -> dict[str, Any] | None:
        """详情要显示的那台实验：`?exp=` 指定；没指定就选"采纳最优"，再退账本 main_exp，再退第一台。"""
        wanted = self._query_first("exp")
        rows = self.experiments
        if not rows:
            return None
        if wanted:
            match = next((row for row in rows if row["exp_id"] == wanted), None)
            if match is not None:
                return match
        for row in rows:
            if row["best_adopted"]:
                return row
        for row in rows:
            if row["champion"]:
                return row
        return rows[0]

    def exp_card(self, row: dict[str, Any]) -> dict[str, Any]:
        """这台实验的卡：结构化字段来自账本，原文（`card_file`）若在文档白名单里就一并渲染。"""
        card = row.get("card_data") if isinstance(row.get("card_data"), dict) else {}
        path = str(card.get("card_file") or "")
        original = None
        if path:
            try:
                rel = Path(path).resolve().relative_to(self.workspace.root).as_posix()
            except (OSError, ValueError):
                rel = ""
            if rel and rel in {doc["id"] for doc in self.reports}:
                try:
                    text = self.workspace.read_report(rel)
                except facts.FactsError:
                    text = ""
                if text:
                    original = {"rel": rel, "html": mdlite.render(text), "url": self.report_url(rel)}
        change = card.get("change") if isinstance(card.get("change"), dict) else {}
        prediction = card.get("prediction") if isinstance(card.get("prediction"), dict) else {}
        equivalence = card.get("equivalence") if isinstance(card.get("equivalence"), dict) else {}
        return {
            "title": str(card.get("title") or ""),
            "rationale": str(card.get("rationale") or ""),
            "expected_gain": str(card.get("expected_gain") or ""),
            "may_affect_accuracy": card.get("may_affect_accuracy"),
            "cards": card.get("cards"),
            "baseline_exp_id": card.get("baseline_exp_id"),
            "branch_from": card.get("branch_from"),
            "card_file": path,
            "original": original,
            "diagnosis_id": str(card.get("diagnosis_id") or ""),
            "mechanism": str(card.get("mechanism") or ""),
            "surface": str(change.get("surface") or ""),
            "scope": str(change.get("scope") or ""),
            "prediction": {
                "metric": str(prediction.get("metric") or ""),
                "direction": str(prediction.get("direction") or ""),
                "low": prediction.get("low"),
                "high": prediction.get("high"),
            },
            "equivalence": {"level": str(equivalence.get("level") or ""), "evidence": str(equivalence.get("evidence") or "")},
            "fallback": str(card.get("fallback") or ""),
            "probe_first": card.get("probe_first"),
        }

    def exp_entries(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        """这台实验目录里有什么（只列一层，路径由 state 推出，不接受客户端传路径）。"""
        exp_dir = str(row.get("exp_dir") or "")
        if not exp_dir:
            return []
        path = Path(exp_dir)
        try:
            path.resolve().relative_to(self.workspace.root)
        except (OSError, ValueError):
            return []
        return facts.list_dir(path, limit=40)

    # ------------------------------------------------------------------ URL

    def url(self, key: str) -> str:
        if key == "steps":
            return "/steps"
        if key == "about":
            return "/about"
        if not self.run_id:
            return "/"
        base = f"/r/{self.run_id}"
        if key == "overview":
            return base + "/"
        if key == "raw":
            return f"/api/run/{self.run_id}/raw/state"
        if key == "steps":
            return "/steps"
        return f"{base}/{key}"


# ----------------------------------------------------------------------
# 路由
# ----------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "rsi-webui/0.1"
    protocol_version = "HTTP/1.1"
    verbose = False

    # --------------------------------------------------------------- 入口

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            self._route_get(parsed.path, query)
        except HttpError as error:
            self._fail(error.status, error.code, str(error))
        except ConnectionError:
            # 浏览器关掉了 SSE、或提前断开（Windows 上是 ConnectionAbortedError）：
            # 这不是错误，什么都不用说。
            return
        except Exception as error:  # noqa: BLE001 - 观察台自己的 bug 不该让整个进程倒掉
            self._fail(500, "read_error", f"{type(error).__name__}: {error}")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/command":
            self._command()
            return
        self._fail(404, "not_found", f"no such endpoint: {self.path}")

    def _command(self) -> None:
        """控制面：网页发出的命令一律走 `MessageBus` 投到 workflow 邮箱（和 CLI 同一条路径）。"""
        try:
            # 先把请求体读完（哪怕要拒收）：HTTP/1.1 keep-alive 下留着没读的 body，
            # 下一次复用这条连接就会被对端 RST，表现成偶发的 ConnectionAborted。
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > 1_000_000:
                self.close_connection = True
                raise HttpError(400, "请求体过大")
            raw = self.rfile.read(length) if length else b""
            if not getattr(self.server, "enable_control", False):
                self._json(
                    403,
                    {
                        "ok": False,
                        "error": {
                            "code": "forbidden",
                            "message": "控制面没开：起服务时加 --enable-control 才能发命令。",
                        },
                    },
                )
                return
            if not raw:
                raise HttpError(400, "请求体缺失")
            body = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(body, dict):
                raise HttpError(400, "请求体必须是 JSON 对象")
            if body.get("confirm") is not True:
                raise HttpError(400, "命令必须带 confirm=true（页面上的二次确认没走完）")
            run_id = self._require_run(self.server.workspace, str(body.get("run_id") or ""))  # type: ignore[attr-defined]
            message_type = str(body.get("message_type") or "")
            payload = body.get("payload")
            if not isinstance(payload, dict):
                raise HttpError(400, "payload 必须是对象")
            receipt = control.send_command(
                self.server.workspace,  # type: ignore[attr-defined]
                run_id=run_id,
                message_type=message_type,
                payload=payload,
            )
            self._json(
                200,
                {
                    "ok": True,
                    "data": {
                        "receipt": receipt,
                        "hint": "已投递给 workflow；状态变化看账本（本页会自动刷新），不在这个回执里。",
                    },
                },
            )
        except HttpError as error:
            self._fail(error.status, error.code, str(error))
        except control.ControlError as error:
            self._fail(error.status, error.code, str(error))
        except ConnectionError:
            return
        except Exception as error:  # noqa: BLE001
            self._fail(500, "control_error", f"{type(error).__name__}: {error}")

    # --------------------------------------------------------------- 路由

    def _route_get(self, path: str, query: dict[str, list[str]]) -> None:
        workspace = self.server.workspace  # type: ignore[attr-defined]
        if path in ("/", ""):
            run_id = self._first(query, "run") or self._latest_run(workspace)
            if run_id:
                self._redirect(f"/r/{run_id}/")
                return
            self._html(pages.overview(Context(workspace=workspace)))
            return
        if path == "/steps":
            self._html(pages.steps_page(Context(workspace=workspace)))
            return
        if path == "/about":
            self._html(pages.about(Context(workspace=workspace)))
            return
        if path.startswith("/static/"):
            self._static(path.split("/static/", 1)[1])
            return
        if path == "/api/stream":
            run_id = self._require_run(workspace, self._first(query, "run"))
            self._stream(workspace, run_id)
            return
        if path.startswith("/api/"):
            self._route_api(path, query, workspace)
            return
        if path.startswith("/r/"):
            self._route_page(path, query, workspace)
            return
        self._fail(404, "not_found", f"no such path: {path}")

    def _route_page(self, path: str, query: dict[str, list[str]], workspace: facts.Workspace) -> None:
        parts = [unquote(part) for part in path.strip("/").split("/")]
        # /r/<run>/... 或 /r/<run>
        if len(parts) < 2 or parts[1] == "":
            self._fail(400, "bad_request", "missing run id")
            return
        run_id = self._require_run(workspace, parts[1])
        rest = parts[2:]
        ctx = Context(
            workspace=workspace,
            run_id=run_id,
            selected_exp=self._first(query, "exp"),
            query=query,
            control_enabled=bool(self.server.enable_control),  # type: ignore[attr-defined]
        )
        if not rest:
            # `/r/<run>/` 就是总览——不要再重定向一次，否则自己指自己。
            self._html(pages.overview(ctx))
            return
        name = rest[0]
        if name == "experience" and len(rest) == 2 and rest[1].endswith(".txt"):
            self._experience_text(ctx, rest[1][: -len(".txt")])
            return
        if name == "frag" and len(rest) == 2:
            builder = FRAGMENTS.get(rest[1])
            if builder is None:
                self._fail(404, "not_found", f"no such fragment: {rest[1]}")
                return
            self._html(builder(ctx))
            return
        builder = PAGES.get(name)
        if builder is None:
            self._fail(404, "not_found", f"no such page: {name}")
            return
        self._html(builder(ctx))

    def _route_api(self, path: str, query: dict[str, list[str]], workspace: facts.Workspace) -> None:
        parts = [unquote(part) for part in path.strip("/").split("/")]
        # /api/steps.json  /api/graph.json  /api/run/<run>/...
        if path == "/api/steps.json":
            self._json(200, {"ok": True, "data": steps_mod.export()})
            return
        if path == "/api/graph.json":
            kind = self._first(query, "kind") or graph_mod.RUN
            if kind not in (graph_mod.RUN, graph_mod.EXPERIMENT):
                self._fail(400, "bad_request", f"kind must be run or experiment: {kind}")
                return
            run_id = self._first(query, "run")
            state = workspace.read_state(run_id)[0] if run_id else None
            current = str((state or {}).get("stage") or "") or None
            built = graph_mod.build(kind, current=current)
            self._json(
                200,
                {
                    "ok": True,
                    "data": {
                        "summary": graph_mod.summary(built),
                        "nodes": [asdict(node) for node in built.nodes],
                        "edges": [asdict(edge) for edge in built.edges],
                    },
                },
            )
            return
        if len(parts) < 3 or parts[1] != "run":
            self._fail(404, "not_found", f"no such api: {path}")
            return
        run_id = self._require_run(workspace, parts[2])
        ctx = Context(workspace=workspace, run_id=run_id, query=query)
        tail = parts[3:]
        if tail == ["summary.json"]:
            self._json(
                200,
                {
                    "ok": True,
                    "data": {
                        "head": ctx.head,
                        "kpis": ctx.kpis,
                        "metric_cards": ctx.metric_cards,
                        "series": ctx.series,
                        "stages": ctx.track,
                        "waiting": ctx.waiting,
                        "experiments": ctx.experiments,
                        "unacked_incidents": ctx.unacked_incidents,
                        "state_bytes": ctx.state_size["bytes"],
                    },
                },
            )
            return
        if tail == ["waits.json"]:
            self._json(200, {"ok": True, "data": {"rows": _strip_sent(ctx.waits), "summary": ctx.waiting}})
            return
        if tail == ["chain.json"]:
            limit = _int(self._first(query, "limit"), 300)
            self._json(200, {"ok": True, "data": {"rows": _strip_envelopes(ctx.chain(limit=limit))}})
            return
        if tail == ["incidents.json"]:
            include_acked = (self._first(query, "acked") or "") in ("1", "true", "all")
            severity = self._first(query, "severity")
            rows = view.incident_rows(
                ctx.state or {}, ctx.incidents, severity=severity, include_acked=include_acked
            )
            self._json(200, {"ok": True, "data": {"rows": rows, "streaks": ctx.streaks}})
            return
        if tail == ["experiments.json"]:
            self._json(200, {"ok": True, "data": {"rows": ctx.experiments}})
            return
        if tail == ["contract"]:
            text = ctx.contract_text
            if not text:
                self._fail(404, "not_found", "contract.yaml 读不到（账本 contract_path 为空或在 workdir 之外）")
                return
            self._text(text, filename="contract.yaml")
            return
        if tail == ["report"]:
            doc = self._first(query, "doc") or ""
            try:
                text = ctx.workspace.read_report(doc)
            except (facts.FactsError, OSError) as error:
                self._fail(404, "not_found", str(error))
                return
            self._text(text, filename=doc.rsplit("/", 1)[-1])
            return
        if tail == ["experiences.json"]:
            rows = [{key: value for key, value in row.items() if key != "body"} for row in ctx.experiences]
            self._json(
                200,
                {
                    "ok": True,
                    "data": {
                        "rows": rows,
                        "summary": ctx.experience_summary,
                        "reviews": ctx.reviews,
                        "citations": ctx.citation_rows,
                        "retrievals": ctx.retrieval_rows,
                    },
                },
            )
            return
        if len(tail) == 2 and tail[0] == "review":
            review_id = tail[1].replace(".json", "")
            if not SAFE_ID.fullmatch(review_id):
                self._fail(400, "bad_request", f"bad review_id: {review_id}")
                return
            packages = ctx.workspace.review_packages()
            package = packages.get(review_id)
            if package is None:
                self._fail(404, "not_found", f"no review package: {review_id}")
                return
            self._json(200, {"ok": True, "data": {"package": package, "window": ctx.review_windows.get(review_id)}})
            return
        if tail == ["bus.json"]:
            self._json(200, {"ok": True, "data": {"rows": _strip_bus(ctx.bus)}})
            return
        if tail == ["raw", "state"]:
            self._raw_state(ctx, run_id)
            return
        if tail == ["dir"]:
            self._dir_listing(ctx, self._first(query, "key"))
            return
        if len(tail) == 3 and tail[0] == "message":
            self._message(ctx, tail[1], tail[2])
            return
        self._fail(404, "not_found", f"no such api: {path}")

    # --------------------------------------------------------------- 具体接口

    def _experience_text(self, ctx: Context, experience_id: str) -> None:
        """一条经验的纯文本（拷不出来时用这个链接全选复制）。"""
        if not SAFE_ID.fullmatch(experience_id):
            self._fail(400, "bad_request", f"bad experience_id: {experience_id}")
            return
        row = next((item for item in ctx.experiences if item["id"] == experience_id), None)
        if row is None:
            self._fail(404, "not_found", f"no such experience: {experience_id}")
            return
        self._text(view.experience_text(row), filename=f"{experience_id}.md")

    def _text(self, body: str, *, filename: str | None = None) -> None:
        payload = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        self.end_headers()
        self.wfile.write(payload)

    def _raw_state(self, ctx: Context, run_id: str) -> None:
        path = ctx.workspace.run_dir(run_id) / "state.json"
        if not path.exists():
            self._fail(404, "not_found", "no state.json")
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Disposition", f'inline; filename="{run_id}-state.json"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _dir_listing(self, ctx: Context, key: str | None) -> None:
        """只列"服务端自己推出来的"目录：`workdir` 或 `exp:<id>`；不接受任意路径。"""
        wanted = str(key or "workdir")
        rows = ctx.artifacts
        match = next((row for row in rows if row["label"] == wanted or row["path"] == wanted), None)
        if match is None:
            self._fail(400, "bad_request", f"unknown dir key: {wanted}")
            return
        path = Path(match["path"])
        self._json(
            200,
            {
                "ok": True,
                "data": {"key": wanted, "path": str(path), "exists": path.is_dir(), "entries": facts.list_dir(path, limit=200)},
            },
        )

    def _message(self, ctx: Context, role: str, message_id: str) -> None:
        try:
            validate_role_name(role, field="role")
        except ProtocolError as error:
            self._fail(400, "bad_request", str(error))
            return
        if not SAFE_ID.fullmatch(message_id):
            self._fail(400, "bad_request", f"bad message_id: {message_id}")
            return
        for envelope in ctx.workspace.read_inbox(role):
            if envelope.get("message_id") == message_id:
                waits = (ctx.state or {}).get("waits") or {}
                wait_id = str(envelope.get("task_id") or (envelope.get("payload") or {}).get("call_id") or "")
                self._json(
                    200,
                    {"ok": True, "data": {"envelope": envelope, "role": role, "wait": waits.get(wait_id)}},
                )
                return
        self._fail(404, "not_found", f"no message {message_id} in {role}")

    # ------------------------------------------------------------------ SSE

    def _stream(self, workspace: facts.Workspace, run_id: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last = workspace.fingerprint(run_id, experiences=True)
        self._write_chunk(b"retry: 2000\n\n")
        heartbeat = time.time()
        try:
            while True:
                time.sleep(SSE_TICK_SECONDS)
                marks = workspace.fingerprint(run_id, experiences=True)
                topics = _topics_changed(last, marks)
                if topics:
                    last = marks
                    for topic in topics:
                        self._write_chunk(
                            f"event: {topic}\ndata: {json.dumps({'topic': topic})}\n\n".encode("utf-8")
                        )
                elif time.time() - heartbeat >= SSE_HEARTBEAT_SECONDS:
                    heartbeat = time.time()
                    self._write_chunk(b": ping\n\n")
        except ConnectionError:
            return  # 页面关了/刷新了：这条流结束就行

    def _write_chunk(self, payload: bytes) -> None:
        self.wfile.write(payload)
        self.wfile.flush()

    # --------------------------------------------------------------- 输出

    def _html(self, body: str, status: int = 200) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, status: int, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _fail(self, status: int, code: str, message: str) -> None:
        if self.path.startswith("/api/"):
            self._json(status, {"ok": False, "error": {"code": code, "message": message}})
            return
        body = f"<h1>{status}</h1><p>{pages.esc(message)}</p><p><a href=\"/\">回首页</a></p>"
        self._html(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f"<title>{status}</title><link rel=\"stylesheet\" href=\"/static/style.css\"></head>"
            f'<body><main>{body}</main></body></html>',
            status=status,
        )

    def _static(self, name: str) -> None:
        file = STATIC_FILES.get(name)
        if file is None:
            self._fail(404, "not_found", f"no such static file: {name}")
            return
        path = Path(__file__).resolve().parent / "static" / name
        try:
            payload = path.read_bytes()
        except OSError:
            self._fail(404, "not_found", f"static file unreadable: {name}")
            return
        self.send_response(200)
        self.send_header("Content-Type", file)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(payload)

    # ------------------------------------------------------------- 小工具

    def _require_run(self, workspace: facts.Workspace, run_id: str | None) -> str:
        text = str(run_id or "")
        if not SAFE_ID.fullmatch(text):
            raise HttpError(400, f"bad run id: {text!r}")
        if not (workspace.run_dir(text) / "state.json").exists():
            raise HttpError(404, f"unknown run: {text}", "not_found")
        return text

    def _latest_run(self, workspace: facts.Workspace) -> str | None:
        runs = workspace.run_ids()
        if not runs:
            return None
        def stamp(run_id: str) -> float:
            try:
                return (workspace.run_dir(run_id) / "state.json").stat().st_mtime
            except OSError:
                return 0.0
        return max(runs, key=stamp)

    def _first(self, query: dict[str, list[str]], key: str) -> str | None:
        values = query.get(key) or []
        return values[0] if values else None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 父类签名
        if self.verbose:
            super().log_message(format, *args)


class UiServer(ThreadingHTTPServer):
    """一个 workspace 一个服务；名单里的 run 也在这个 workspace 里。"""

    daemon_threads = True
    # Windows 上 SO_REUSEADDR 允许"两个进程绑同一端口"（后绑的那个悄悄接管连接），
    # 于是端口被占时会表现成"我的页面返回了别人的内容"。这里关掉它：端口被占就报错，
    # 让人自己换端口——观察台不该悄悄服务到另一个站点上。
    allow_reuse_address = False

    def __init__(
        self,
        address: tuple[str, int],
        workspace: facts.Workspace,
        *,
        verbose: bool = False,
        enable_control: bool = False,
    ) -> None:
        self.workspace = workspace
        self.enable_control = bool(enable_control)
        handler = type("BoundHandler", (Handler,), {"verbose": verbose})
        super().__init__(address, handler)

    @property
    def url(self) -> str:
        host, port = self.server_address[0], self.server_address[1]
        shown = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
        return f"http://{shown}:{port}"


# ----------------------------------------------------------------------
# 辅助：把大字段从 JSON 接口里摘掉（信封的 payload 仍可在 message 接口取全量）
# ----------------------------------------------------------------------


def _strip_sent(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    clean = []
    for row in rows:
        item = dict(row)
        sent = item.pop("sent", None)
        if isinstance(sent, dict):
            item["sent_message_id"] = sent.get("message_id")
            item["sent_type"] = sent.get("message_type")
        clean.append(item)
    return clean


def _strip_envelopes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    clean = []
    for row in rows:
        item = dict(row)
        envelope = item.pop("envelope", None)
        payload = item.pop("payload", None)
        item["payload_keys"] = sorted(payload) if isinstance(payload, dict) else []
        item["message_id"] = item.get("message_id") or (envelope or {}).get("message_id")
        clean.append(item)
    return clean


def _strip_bus(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: value for key, value in row.items() if key not in ("log_tail",)} for row in rows]


def _topics_changed(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    """指纹变了就推对应的 topic——按文件**在哪一类目录下**判断，不靠文件名猜。

    账本（`flow_runs/`）一变：概览/等待/实验/事故都重画，人评窗口也在账本里，经验块一起重画；
    邮箱（`mailbox/`）新消息：交互链与总线重画；经验库（`experiences/`）变化：只重画经验块。
    """
    changed = {path for path, mark in after.items() if before.get(path) != mark}
    changed |= {path for path in before if path not in after}
    if not changed:
        return []

    def parts(path: str) -> tuple[str, ...]:
        return Path(path).parts

    state_changed = any(
        "flow_runs" in parts(path) or Path(path).name in ("state.json", "incidents.jsonl") for path in changed
    )
    experience_changed = any("experiences" in parts(path) for path in changed)
    inbox_changed = any(Path(path).name == "inbox.jsonl" for path in changed)
    other_mailbox_changed = any(
        "mailbox" in parts(path) and Path(path).name != "inbox.jsonl" for path in changed
    )

    topics: list[str] = []
    if state_changed:
        topics.extend(["summary", "waits", "experiments", "incidents", "experience"])
    if experience_changed:
        topics.append("experience")
    if inbox_changed:
        topics.extend(["chain", "bus", "summary"])
    elif other_mailbox_changed:
        topics.append("bus")
    seen: list[str] = []
    for topic in topics:
        if topic not in seen:
            seen.append(topic)
    return seen


def _int(value: str | None, default: int) -> int:
    try:
        return max(1, min(2000, int(str(value))))
    except (TypeError, ValueError):
        return default


def serve(
    *,
    workdir: str | Path,
    port: int = 8765,
    bind: str = "127.0.0.1",
    handlers_file: str | Path | None = None,
    verbose: bool = False,
    enable_control: bool = False,
) -> None:
    """起服务并一直跑（Ctrl-C 退出）。"""
    workspace = facts.Workspace.open(workdir, handlers_file=handlers_file)
    server = UiServer((bind, int(port)), workspace, verbose=verbose, enable_control=enable_control)
    gate = "控制面已开（能发 experience.review / incident.ack / run.stop / experiments.abort）" if enable_control else "只读（不发命令）"
    print(f"[rsi-webui] {server.url}  workdir={workspace.root}  {gate}", flush=True)
    print(f"[rsi-webui] runs={workspace.run_ids() or '（还没有 run）'}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


__all__ = ["Context", "Handler", "HttpError", "PAGES", "FRAGMENTS", "SAFE_ID", "UiServer", "serve"]
