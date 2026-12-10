"""文件职责：L7 证据账本——把每一步的请求、回执、状态迁移、判定、成本与版本按追加写落盘，供自进化（离线）读取。

L7 evidence ledger (append-only). Written by the engine, read offline by `rsi.evolve`.

职责范围（只管"记"，不管"判"）：
- 管：`Ledger`——绑定一个 run 的 `evidence/` 目录，把六类记录追加写进去（`step` / `reply` /
  `transition` / `outcome` / `cost` / `version`），另加一条 `round`（一轮的诊断上下文）；
  `snapshot(state)` 给 engine 留底用；`code_version(path)` 采代码版本（commit + 改动摘要）。
- 不管：任何判定、任何流程分支、任何重试。记录失败**绝不**影响流程——所有写入都吞异常，
  只尽量往 `evidence/errors.jsonl` 记一笔。

三条约定：
- **只追加**：一个流一个 `.jsonl`，一行一条，写完 fsync；不改历史行。
- **agent 不可写**：只有 engine 调它（agent 在邮箱与任务里，够不到这个目录）。
- **摘要 + 引用**：大对象（契约、最终测试视图、io_spec）不进证据，只留 sha256 与字节数；
  需要原文的按路径回读产物区。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..messages import MessageEnvelope, MessageKind, MessageStatus, utc_now

EVIDENCE_DIRNAME = "evidence"

# 这些载荷字段值小、日后有用，原样留一份；其余字段只进 sha256。
_VIEW_KEYS = (
    "workdir",
    "exp_id",
    "baseline_exp_id",
    "round",
    "role",
    "operation",
    "decision",
    "verdict",
    "reason",
    "label",
    "status",
    "scope",
    "trigger",
    "experience_ids",
    "cited_experiences",
    "cards",
    "title",
    "titles",
    "concurrency",
    "concurrencies",
    "alloc_id",
    "request_id",
    "analysis_report",
    "experiment_cards",
    "target_reached",
    "verdict_reasons",
)

# 单个字符串 / 列表值的长度上限：证据要能读，不要变成第二个产物库。
_CLIP = 600
# 源码 diff 入证据的上限；超过就只留摘要。
_MAX_PATCH_BYTES = 512 * 1024
# 同进程里同一个路径的版本只采一次（见 `code_version`）。
_VERSION_CACHE: dict[str, dict[str, Any]] = {}
# 同一个经验库根只算一次版本（见 `library_revision`）。
_LIBRARY_CACHE: dict[str, dict[str, Any]] = {}


def canonical(value: Any) -> str:
    """把任意可 JSON 化的值变成稳定的字符串，用来算摘要（键有序、无多余空白）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    """算出值的 sha256（hex）。"""
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _clip(value: Any, limit: int = _CLIP) -> Any:
    """把过长的值截断成可读的摘要（递归处理列表与字典）。"""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"…(+{len(value) - limit})"
    if isinstance(value, list):
        head = [_clip(item, limit) for item in value[:20]]
        return head if len(value) <= 20 else head + [f"…(+{len(value) - 20})"]
    if isinstance(value, dict):
        return {str(key): _clip(item, limit) for key, item in list(value.items())[:20]}
    return value


def payload_view(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """载荷里"值得留原文"的那几个字段（其余只进摘要），并把太长的值截断。

    subAgent 的完成回执把结果包在 `output` 里（`{"output": {...}}`），所以先把那层拆开再看，
    否则 `cited_experiences` / `exp_id` 这类字段永远取不到。
    """
    if not isinstance(payload, Mapping):
        return {}
    sources: list[Mapping[str, Any]] = [payload]
    inner = payload.get("output")
    if isinstance(inner, Mapping):
        sources.append(inner)
    view: dict[str, Any] = {}
    for key in _VIEW_KEYS:
        for source in sources:
            if key in source:
                view[key] = _clip(source[key])
                break
    return view


def payload_digest(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """载荷的指纹：sha256 + 字节数（大对象不落证据，靠它认同一份载荷）。"""
    if not isinstance(payload, Mapping):
        return {"sha256": "", "bytes": 0}
    body = canonical(payload)
    return {"sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(), "bytes": len(body.encode("utf-8"))}


# ----------------------------------------------------------------------
# 代码版本：自进化要"吃掉当时版本的代码"，所以版本必须进证据
# ----------------------------------------------------------------------


def _git(path: str | Path, *args: str, timeout: float = 10.0) -> str | None:
    """在 `path` 里跑一条 git 命令；不是仓库、没装 git、超时都返回 None（不影响流程）。"""
    try:
        done = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            # 仓库里有中文注释，Windows 默认按 GBK 解码会炸；一律按 UTF-8 读，坏字节替换掉。
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout


def code_version(path: str | Path) -> dict[str, Any]:
    """采一份代码版本：HEAD、分支、是否有未提交改动、改动摘要；不是 git 仓库就给出 `available=false`。

    同进程里同一个路径只采一次（一个 handler 进程通常只处理一条消息，缓存无所谓；测试里一个
    进程会起很多 run，缓存能省掉几百次 `git` 调用）。
    """
    target = str(path or "")
    if target in _VERSION_CACHE:
        return _VERSION_CACHE[target]
    version = _code_version(target)
    _VERSION_CACHE[target] = version
    return version


def _code_version(target: str) -> dict[str, Any]:
    """真正去采一次（不缓存的部分）。"""
    if not target or not Path(target).exists():
        return {"path": target, "available": False, "reason": "path_missing"}
    head = _git(target, "rev-parse", "HEAD")
    if head is None:
        return {"path": target, "available": False, "reason": "not_a_git_repo"}
    branch = _git(target, "rev-parse", "--abbrev-ref", "HEAD")
    porcelain = _git(target, "status", "--porcelain")
    numstat = _git(target, "diff", "--numstat", "HEAD")
    version: dict[str, Any] = {
        "path": target,
        "available": True,
        "commit": (head or "").strip(),
        "branch": (branch or "").strip(),
        "dirty_lines": len([line for line in (porcelain or "").splitlines() if line.strip()]),
        "changed_files": len([line for line in (numstat or "").splitlines() if line.strip()]),
    }
    diff = _git(target, "diff", "HEAD")
    if diff is not None:
        raw = diff.encode("utf-8")
        version["diff_bytes"] = len(raw)
        version["diff_sha256"] = hashlib.sha256(raw).hexdigest()
        # 完整 diff 交给账本写到 `evidence/diffs/`（大仓库的 diff 几十上百 KB，不能进 jsonl 一行）。
        version["patch"] = diff
    return version


# ----------------------------------------------------------------------
# 一次处理留底：给 engine 在记录前后各取一张快照
# ----------------------------------------------------------------------


def snapshot(state: Mapping[str, Any]) -> dict[str, Any]:
    """留底 state 里"会被记录的那几个字段"，用于对比这次处理造成了什么变化。

    只取判定与成本用得上的：阶段、轮次、当前最优、以及每个实验的步骤 / 判定 / 决定 / 分卡。
    """
    experiments: dict[str, Any] = {}
    for exp_id, exp in (state.get("experiments") or {}).items():
        if not isinstance(exp, dict):
            continue
        allocation = exp.get("allocation") if isinstance(exp.get("allocation"), dict) else {}
        experiments[str(exp_id)] = {
            "step": exp.get("step"),
            "kind": exp.get("kind"),
            "status": exp.get("status"),
            "verdict": exp.get("verdict"),
            "decision": exp.get("decision"),
            "alloc_id": allocation.get("alloc_id"),
            "card_count": allocation.get("card_count"),
            "released": bool(allocation.get("released_at")),
        }
    batch = state.get("current_batch") if isinstance(state.get("current_batch"), Mapping) else {}
    contract = state.get("contract") if isinstance(state.get("contract"), Mapping) else {}
    return {
        "stage": state.get("stage"),
        "round": state.get("round"),
        # 一批实验的身份：`current_batch` 没有 batch_id，用它的 started_at 当身份。
        "batch_id": batch.get("batch_id") or batch.get("started_at"),
        "main_exp": state.get("main_exp"),
        "baseline": state.get("baseline"),
        # 契约指纹：对齐阶段才有的东西，变了（一次 run 内不该变）也要留痕。
        "contract_sha256": digest(contract) if contract else "",
        "experiments": experiments,
        "stop_reason": state.get("stop_reason"),
        "end_status": state.get("end_status"),
        "code_repo": state.get("code_repo"),
    }


def _wait_started(waits_before: Mapping[str, Any], message: MessageEnvelope) -> float | None:
    """回执对应的那条等待是什么时候发出的（算延迟用）；找不到就返回 None。"""
    key = message.task_id or (message.payload or {}).get("call_id")
    if not key:
        return None
    wait = (waits_before or {}).get(str(key))
    if not isinstance(wait, Mapping):
        return None
    started = wait.get("sent_at")
    return float(started) if isinstance(started, (int, float)) else None


def _ok(message: MessageEnvelope) -> bool:
    """这条进来的消息是不是"顺利办完了"：完成回执看 status，事件看 payload 里有没有 error。"""
    if message.kind == MessageKind.COMPLETION:
        return message.status == MessageStatus.SUCCEEDED
    payload = message.payload if isinstance(message.payload, Mapping) else {}
    if payload.get("error"):
        return False
    status = str(payload.get("status") or "")
    return status not in ("failed", "error", "denied")


# ----------------------------------------------------------------------
# 账本
# ----------------------------------------------------------------------


class Ledger:
    """一个 run 的证据账本：目录固定、写入只追加、失败不影响流程。"""

    def __init__(self, run_dir: str | Path) -> None:
        """绑定 `<run>/evidence/`；目录不在这里建（第一次写的时候建）。"""
        self.run_dir = Path(run_dir)
        self.root = self.run_dir / EVIDENCE_DIRNAME
        self.written = 0
        self.failed = 0

    # -- 底层：追加一行 --------------------------------------------------

    def path(self, stream: str) -> Path:
        """某个流的文件路径（`evidence/<stream>.jsonl`）。"""
        return self.root / f"{stream}.jsonl"

    def append(self, stream: str, record: Mapping[str, Any]) -> bool:
        """往某个流追加一条记录（一行 JSON + fsync）。写失败只记一笔，返回 False，绝不抛。"""
        body = dict(record)
        body.setdefault("at", utc_now())
        body.setdefault("stream", stream)
        line = canonical(body) + "\n"
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(self.path(stream), "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            self.written += 1
            return True
        except OSError as error:
            self.failed += 1
            self._note_error(stream, f"{type(error).__name__}: {error}")
            return False

    def _note_error(self, stream: str, detail: str) -> None:
        """记录一次写失败（尽力而为；这里再失败就彻底放弃）。"""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(self.path("errors"), "a", encoding="utf-8") as handle:
                handle.write(canonical({"at": utc_now(), "stream": stream, "error": detail}) + "\n")
        except OSError:
            return

    # -- 六类记录 --------------------------------------------------------

    def version(self, kind: str, payload: Mapping[str, Any]) -> None:
        """版本记录：run 起点（流程代码 / 契约 / 判定定义 / 经验库）与每个实验的代码版本。

        代码版本里的完整 diff 不写进 jsonl（一行几 KB 到上百 KB 都不可读），而是落到
        `evidence/diffs/<kind>-<sha8>.patch`，记录里只留路径与摘要。
        """
        body: dict[str, Any] = {"kind": kind, **dict(payload)}
        code = body.get("code")
        if isinstance(code, dict) and code.get("patch"):
            patch = str(code.pop("patch"))
            path = self._write_patch(str(body.get("kind") or kind), code, patch)
            if path:
                code["diff_path"] = path
        self.append("version", body)

    def _write_patch(self, kind: str, code: Mapping[str, Any], patch: str) -> str | None:
        """把完整 diff 写到 `evidence/diffs/`，返回相对路径；太大或写不进就返回 None。"""
        raw = patch.encode("utf-8")
        if len(raw) > _MAX_PATCH_BYTES:
            return None
        fingerprint = str(code.get("diff_sha256") or "diff")[:8]
        name = f"{kind}-{fingerprint}.patch"
        try:
            folder = self.root / "diffs"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(patch, encoding="utf-8")
        except OSError as error:
            self.failed += 1
            self._note_error("diffs", f"{type(error).__name__}: {error}")
            return None
        return f"diffs/{name}"

    def begin(self, state: Mapping[str, Any], outbound: Iterable[MessageEnvelope] = ()) -> None:
        """run 起点：把流程代码版本、契约指纹、步骤定义版本、经验库版本与首个批次记下来。"""
        contract = state.get("contract") if isinstance(state.get("contract"), Mapping) else {}
        self.append(
            "run",
            {
                "event": "start",
                "run_id": state.get("run_id"),
                "workdir": state.get("workdir"),
                "workspace_mode": state.get("workspace_mode"),
                "spec_version": state.get("spec_version"),
                "roles": state.get("roles"),
                "contract_sha256": digest(contract) if contract else "",
                "contract_keys": sorted(contract) if contract else [],
            },
        )
        self.version(
            "workflow",
            {
                "scope": "run",
                "run_id": state.get("run_id"),
                # 流程代码就是 hongteng 仓库本身（engine / phases / experiment / judge / compare）。
                "code": code_version(self._repo_root()),
                "spec_version": state.get("spec_version"),
            },
        )
        library = _library_root()
        if library is not None:
            self.version("library", {"scope": "run", "run_id": state.get("run_id"), "revision": library_revision(library)})
        # 起点也是一次迁移：没有这一步，回放时"从哪来"就断了。
        self.append(
            "transition",
            {
                "run_id": state.get("run_id"),
                "owner": "run",
                "from": None,
                "to": state.get("stage"),
                "round": state.get("round"),
                "by": "run.start",
            },
        )
        for envelope in outbound:
            self._step(state, envelope, stage=state.get("stage"), event="run_start")

    def record_handle(
        self,
        state: Mapping[str, Any],
        *,
        incoming: MessageEnvelope,
        outbound: Iterable[MessageEnvelope],
        waits_before: Mapping[str, Any] | None = None,
        before: Mapping[str, Any] | None = None,
        now: float | None = None,
        source: str = "",
    ) -> None:
        """一次处理的全套留痕：进来的一条、出去的各条、状态迁移、判定、成本、轮次上下文。

        engine 每处理一条消息调一次（`create_and_start` 用 `begin`）。这里不判对错，只照实记。
        """
        previous = dict(before or {})
        sent = list(outbound)
        started = _wait_started(waits_before or {}, incoming)
        at = float(now) if isinstance(now, (int, float)) else None
        self.append(
            "reply",
            {
                "run_id": state.get("run_id"),
                "stage": state.get("stage"),
                "round": state.get("round"),
                "kind": str(getattr(incoming.kind, "value", incoming.kind)),
                "message_type": incoming.message_type,
                "actor": incoming.actor,
                "task_id": incoming.task_id,
                "call_id": (incoming.payload or {}).get("call_id") if isinstance(incoming.payload, Mapping) else None,
                "operation": (incoming.payload or {}).get("operation") if isinstance(incoming.payload, Mapping) else None,
                "status": getattr(incoming.status, "value", incoming.status),
                "ok": _ok(incoming),
                "error": _clip(
                    (incoming.payload or {}).get("error")
                    or (incoming.payload or {}).get("reason")
                    or "",
                    300,
                ),
                "sha256": payload_digest(incoming.payload)["sha256"],
                "bytes": payload_digest(incoming.payload)["bytes"],
                "view": payload_view(incoming.payload),
                "latency_seconds": round(float(at) - started, 3) if (at is not None and started is not None) else None,
                "source": source,
                "produced": len(sent),
            },
        )
        for envelope in sent:
            self._step(state, envelope, stage=state.get("stage"), event="send", inbound=incoming.message_type)
            self._release_step(state, envelope)
        self._contract_version(state, previous)
        self._transitions(state, previous, incoming=incoming)
        self._costs(state, previous)
        self._round_context(state, previous, incoming=incoming)

    def _contract_version(self, state: Mapping[str, Any], previous: Mapping[str, Any]) -> None:
        """契约第一次出现（对齐阶段完成）时记一份指纹：字段名清单 + sha256。

        契约就是"算不算数"的定义，所以它进证据的时机必须是**被接受的那一刻**——run 起点还没有
        契约（那时 state["contract"] 是 None），只在起点记会永远记成空。
        """
        contract = state.get("contract") if isinstance(state.get("contract"), Mapping) else {}
        if not contract:
            return
        fingerprint = digest(contract)
        if previous.get("contract_sha256") == fingerprint:
            return
        self.version(
            "contract",
            {
                "scope": "run",
                "run_id": state.get("run_id"),
                "sha256": fingerprint,
                "schema_version": contract.get("schema_version"),
                "keys": sorted(contract),
                "evaluation": contract.get("evaluation"),
                "optimization": contract.get("optimization"),
                "execution": contract.get("execution"),
                "review": contract.get("review"),
            },
        )

    def _step(
        self,
        state: Mapping[str, Any],
        envelope: MessageEnvelope,
        *,
        stage: Any,
        event: str,
        inbound: str = "",
    ) -> None:
        """一条出去的请求：谁发的、发给谁、哪一步、载荷指纹与可读摘要。"""
        payload = envelope.payload if isinstance(envelope.payload, Mapping) else {}
        self.append(
            "step",
            {
                "event": event,
                "run_id": state.get("run_id"),
                "stage": stage,
                "round": state.get("round"),
                "message_type": envelope.message_type,
                "actor": envelope.actor,
                "recipient": envelope.recipient,
                "task_id": envelope.task_id,
                "call_id": payload.get("call_id"),
                "exp_id": payload.get("exp_id"),
                "operation": payload.get("operation"),
                "state_version": envelope.state_version,
                "sha256": payload_digest(payload)["sha256"],
                "bytes": payload_digest(payload)["bytes"],
                "view": payload_view(payload),
                "inbound": inbound,
            },
        )

    def _transitions(self, state: Mapping[str, Any], previous: Mapping[str, Any], *, incoming: MessageEnvelope) -> None:
        """状态迁移：run 的阶段、以及每个实验的步骤，变了就记一条（含是什么消息推进的）。"""
        run_id = state.get("run_id")
        if previous.get("stage") != state.get("stage"):
            self.append(
                "transition",
                {
                    "run_id": run_id,
                    "owner": "run",
                    "from": previous.get("stage"),
                    "to": state.get("stage"),
                    "round": state.get("round"),
                    "by": incoming.message_type,
                },
            )
        old_exps = previous.get("experiments") or {}
        for exp_id, exp in (state.get("experiments") or {}).items():
            if not isinstance(exp, dict):
                continue
            old = old_exps.get(str(exp_id)) or {}
            if old.get("step") == exp.get("step") and old.get("status") == exp.get("status"):
                continue
            self.append(
                "transition",
                {
                    "run_id": run_id,
                    "owner": str(exp_id),
                    "kind": exp.get("kind"),
                    "from": old.get("step"),
                    "to": exp.get("step"),
                    "status": exp.get("status"),
                    "round": exp.get("round"),
                    "by": incoming.message_type,
                },
            )

    def _costs(self, state: Mapping[str, Any], previous: Mapping[str, Any]) -> None:
        """成本：某个实验拿到卡 / 还了卡，各记一条（卡时由读侧按时间差与卡数算）。"""
        old_exps = previous.get("experiments") or {}
        for exp_id, exp in (state.get("experiments") or {}).items():
            if not isinstance(exp, dict):
                continue
            allocation = exp.get("allocation") if isinstance(exp.get("allocation"), dict) else {}
            alloc_id = allocation.get("alloc_id")
            old = old_exps.get(str(exp_id)) or {}
            if not alloc_id:
                continue
            if old.get("alloc_id") != alloc_id:
                self.append(
                    "cost",
                    {
                        "event": "granted",
                        "run_id": state.get("run_id"),
                        "exp_id": str(exp_id),
                        "kind": exp.get("kind"),
                        "alloc_id": alloc_id,
                        "card_count": allocation.get("card_count"),
                        "cards": _clip(allocation.get("cards") or {}),
                    },
                )
            if bool(allocation.get("released_at")) and not old.get("released"):
                self.append(
                    "cost",
                    {
                        "event": "released",
                        "run_id": state.get("run_id"),
                        "exp_id": str(exp_id),
                        "alloc_id": alloc_id,
                        "card_count": allocation.get("card_count"),
                    },
                )

    def _release_step(self, state: Mapping[str, Any], envelope: MessageEnvelope) -> None:
        """归还卡的调用本身也算"卡时的终点"（experiment 侧不一定回写 `released_at`）。

        口径：卡时算到**发出归还请求**那一刻（实际释放早不到一秒）；归还失败的会在收尾里重发，
        同一 `alloc_id` 只认第一次。
        """
        payload = envelope.payload if isinstance(envelope.payload, Mapping) else {}
        alloc_id = payload.get("alloc_id")
        if envelope.message_type != "resource.release" or not alloc_id:
            return
        # 归还请求里没有 exp_id（只有 workdir + alloc_id），按 alloc_id 从实验表里认回来。
        owner = ""
        for exp_id, exp in (state.get("experiments") or {}).items():
            if isinstance(exp, dict) and (exp.get("allocation") or {}).get("alloc_id") == alloc_id:
                owner = str(exp_id)
                break
        self.append(
            "cost",
            {
                "event": "released",
                "run_id": state.get("run_id"),
                "exp_id": owner or None,
                "alloc_id": alloc_id,
                "card_count": None,
                "by": "resource.release",
            },
        )

    def _round_context(self, state: Mapping[str, Any], previous: Mapping[str, Any], *, incoming: MessageEnvelope) -> None:
        """判定结果与轮次上下文（自进化判断"经验有没有用"要的就是这一条）。

        两件事：① 某个实验出了 verdict / decision → `outcome`；② 轮次变了 → `round`（这一轮
        诊断了什么、出了哪些卡、引用了哪些经验、分了几张卡）。
        """
        run_id = state.get("run_id")
        old_exps = previous.get("experiments") or {}
        for exp_id, exp in (state.get("experiments") or {}).items():
            if not isinstance(exp, dict):
                continue
            old = old_exps.get(str(exp_id)) or {}
            verdict, decision = exp.get("verdict"), exp.get("decision")
            if verdict == old.get("verdict") and decision == old.get("decision"):
                continue
            compare = exp.get("compare") if isinstance(exp.get("compare"), dict) else {}
            self.append(
                "outcome",
                {
                    "run_id": run_id,
                    "exp_id": str(exp_id),
                    "kind": exp.get("kind"),
                    "round": exp.get("round"),
                    "title": _clip(exp.get("title") or "", 200),
                    "verdict": verdict,
                    "decision": decision,
                    "reasons": _clip(compare.get("reasons") or []),
                    "best_qps_per_card": (compare.get("candidate") or {}).get("median")
                    if isinstance(compare.get("candidate"), Mapping)
                    else None,
                    "baseline_qps_per_card": (compare.get("baseline") or {}).get("median")
                    if isinstance(compare.get("baseline"), Mapping)
                    else None,
                    "threshold": compare.get("threshold_qps_per_card"),
                    "by": incoming.message_type,
                },
            )
        if previous.get("round") == state.get("round") and previous.get("batch_id") == (
            (state.get("current_batch") or {}).get("batch_id") or (state.get("current_batch") or {}).get("started_at")
        ):
            return
        batch = state.get("current_batch") or {}
        cards = []
        for exp_id in (batch.get("exp_ids") or []):
            exp = (state.get("experiments") or {}).get(str(exp_id)) or {}
            if isinstance(exp, dict):
                cards.append(
                    {
                        "exp_id": str(exp_id),
                        "title": _clip(exp.get("title") or "", 120),
                        "kind": exp.get("kind"),
                        "baseline_exp_id": exp.get("baseline_exp_id"),
                        "branch_from": exp.get("branch_from"),
                        "card_count": (exp.get("allocation") or {}).get("card_count"),
                        "may_affect_accuracy": exp.get("may_affect_accuracy"),
                    }
                )
        self.append(
            "round",
            {
                "run_id": run_id,
                "round": state.get("round"),
                "batch_id": batch.get("batch_id") or batch.get("started_at"),
                # 同一条轮次上下文可能记两次：轮次刚推进时（还没有卡）与这一批卡登记后（有卡）。
                "phase": "batch_planned"
                if previous.get("batch_id") != (batch.get("batch_id") or batch.get("started_at"))
                else "round_start",
                "cards": cards,
                "diagnoses": sorted((state.get("diagnoses") or {}).keys()),
                "analysis_report": (state.get("analysis_report") or {}).get("path")
                if isinstance(state.get("analysis_report"), Mapping)
                else state.get("analysis_report"),
                "main_exp": (state.get("main_exp") or {}).get("exp_id")
                if isinstance(state.get("main_exp"), Mapping)
                else state.get("main_exp"),
            },
        )

    def _repo_root(self) -> Path:
        """hongteng 仓库根（这个文件在 `<repo>/src/rsi/flow/` 下）。"""
        return Path(__file__).resolve().parents[3]


def _library_root() -> Path | None:
    """共享经验库的默认位置（`skills/knowledge/experience-library`）；不存在就返回 None。"""
    candidate = Path(__file__).resolve().parents[3] / "skills" / "knowledge" / "experience-library"
    return candidate if candidate.is_dir() else None


def library_revision(root: str | Path | None) -> dict[str, Any]:
    """共享经验库的版本：条目数 + 全部条目（相对路径 + sha256）的联合摘要。

    库没有正式版本号，所以用内容本身当版本：同样的内容 = 同样的 revision，可回放、可比较。
    同一个根在同一进程里只算一次（一个 run 只在起点算，成本可接受；测试里会反复起 run）。
    """
    if root is None:
        return {"available": False, "reason": "no_library"}
    key = str(root)
    if key in _LIBRARY_CACHE:
        return _LIBRARY_CACHE[key]
    base = Path(root)
    if not base.is_dir():
        return {"available": False, "reason": "path_missing"}
    entries = 0
    combined = hashlib.sha256()
    for file in sorted(base.rglob("*.md")):
        try:
            body = file.read_bytes()
        except OSError:
            continue
        entries += 1
        combined.update(str(file.relative_to(base)).replace("\\", "/").encode("utf-8"))
        combined.update(hashlib.sha256(body).digest())
    revision = {"available": True, "entries": entries, "revision": combined.hexdigest()[:16]}
    _LIBRARY_CACHE[key] = revision
    return revision


def open_ledger(run_dir: str | Path) -> Ledger:
    """拿到一个 run 的账本（engine 用这个；总是不抛异常）。"""
    return Ledger(run_dir)


__all__ = [
    "EVIDENCE_DIRNAME",
    "Ledger",
    "canonical",
    "code_version",
    "digest",
    "library_revision",
    "open_ledger",
    "payload_digest",
    "payload_view",
    "snapshot",
]
