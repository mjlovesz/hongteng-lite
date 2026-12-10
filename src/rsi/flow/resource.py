"""文件职责：实现 resource 模块的卡与端口资源池——按申请分配、排队、轮询发放与释放，状态落盘并用文件锁串行化。

NPU resource allocation module (`resource`) — non-blocking and file-backed.

职责范围（只管卡与端口，自己的状态自己存）：
- 管：所有机器的可用卡与端口池；按申请分配（先到先得、默认连续卡、可跨机拆分）；
  排队、轮询发放、释放；资源池变更时回收不再可用的分配。
- 不管：谁在哪个阶段用卡、一次实验该用几张卡（由 workflow 与实验卡决定）；
  不启动服务、不做测试；不知道实验内容，只认 `requester` / `exp_id` / `cards`。

Owns the card and port pool of all machines:
- `resource.update`:  initialize or replace the pool (machines, usable cards, port range).
  The user side sends it both for the first initialization and for later card changes.
- `resource.status`:  pool snapshot (usable/free cards per machine, queue, active allocations).
- `resource.apply`:   request N cards for an experiment. Always answers immediately with
  `granted`, `queued` (wait mode) or `denied`; it never blocks waiting for cards.
- `resource.query`:   a queued requester polls with its `request_id`; the head of the queue
  is granted as soon as enough cards are free (first come, first served, no jumping).
- `resource.release`: give the cards of an experiment back (also cancels its queued request).

Allocation state lives in `<workdir>/resource/state.json`, guarded by an OS file lock, so
a release (one process) and polling waiters (other processes) never race for the same cards.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..handler import HandlerContext, HandlerResult, ModuleFailure, PermanentMessageError
from ..messages import MessageEnvelope, new_id, utc_now
from ..filelock import FileLock
from .common import atomic_write, reply_envelope, require_non_empty

DEFAULT_PORTS = {"start": 30000, "end": 39999}


class ResourceError(ValueError):
    """Raised for an invalid resource request or pool definition."""


# ----------------------------------------------------------------------
# Persistence (owned exclusively by `resource`)
# ----------------------------------------------------------------------


def _state_dir(workdir: str | Path) -> Path:
    """返回某个 workdir 下 resource 状态目录的路径。"""
    return Path(workdir) / "resource"


def _state_path(workdir: str | Path) -> Path:
    """返回资源池状态文件 state.json 的路径。"""
    return _state_dir(workdir) / "state.json"


def _lock_path(workdir: str | Path) -> Path:
    # The lock lives in its own file: on Windows `os.replace` cannot overwrite a file
    # that the lock handle still holds open.
    """返回资源池锁文件 .lock 的路径，单独成文件以免 Windows 上覆盖仍被占用的文件。"""
    return _state_dir(workdir) / ".lock"


def _empty_state() -> dict[str, Any]:
    """构造一份未初始化的空资源池状态。"""
    return {
        "schema_version": 1,
        "initialized": False,
        "machines": {},
        "ports": dict(DEFAULT_PORTS),
        "allocations": {},
        "queue": [],
        "updated_at": None,
    }


def load_state(workdir: str | Path) -> dict[str, Any]:
    """读取资源池状态；文件不存在时返回空状态，存在时用读到的字段覆盖默认值。"""
    path = _state_path(workdir)
    if not path.exists():
        return _empty_state()
    data = json.loads(path.read_text(encoding="utf-8"))
    state = _empty_state()
    state.update(data if isinstance(data, dict) else {})
    return state


# ----------------------------------------------------------------------
# Pool helpers
# ----------------------------------------------------------------------


def _positive_int(value: Any, label: str) -> int:
    """校验并返回一个正整数；布尔、非数、非整数或小于 1 都抛 ResourceError。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or int(value) < 1:
        raise ResourceError(f"{label} must be a positive integer")
    return int(value)


def _normalize_cards(raw: Any, machine: str) -> list[str]:
    """把机器声明的卡整理成卡名列表：数字表示按数量生成 npu0 起的一串卡名，列表则去掉空白与重复。"""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        count = _positive_int(raw, f"cards of machine {machine}")
        return [f"npu{index}" for index in range(count)]
    if isinstance(raw, list):
        cards: list[str] = []
        for item in raw:
            text = str(item).strip()
            if text and text not in cards:
                cards.append(text)
        if not cards:
            raise ResourceError(f"machine {machine} has no cards")
        return cards
    raise ResourceError(f"cards of machine {machine} must be a count or a list of card names")


def _active_allocations(state: dict[str, Any]) -> list[dict[str, Any]]:
    """取出状态里所有 state 为 active 的分配。"""
    return [item for item in state["allocations"].values() if item.get("state") == "active"]


def _free_cards(state: dict[str, Any], machine: str) -> list[str]:
    """算某台机器当前没被任何活动分配占用的卡，按机器声明的顺序返回。"""
    used: set[str] = set()
    for allocation in _active_allocations(state):
        used.update((allocation.get("cards") or {}).get(machine) or [])
    info = state["machines"].get(machine) or {}
    return [card for card in info.get("available", []) if card not in used]


def _used_ports(state: dict[str, Any], machine: str) -> set[int]:
    """收集某台机器已被活动分配占用的端口号。"""
    used: set[int] = set()
    for allocation in _active_allocations(state):
        used.update(int(port) for port in (allocation.get("ports") or {}).get(machine) or [])
    return used


def _capacity(state: dict[str, Any]) -> int:
    """算整个资源池所有机器的可用卡总数。"""
    return sum(len(info.get("available") or []) for info in state["machines"].values())


def _contiguous_pick(order: list[str], free: list[str], count: int) -> list[str] | None:
    """在机器的卡顺序里找一段最短的、包含 count 张相邻空闲卡的连续区间。做法：按机器卡顺序扫一遍，把连续空闲的卡攒成段，取长度不小于 count 的最短一段再截取前 count 张。

    The shortest run of `count` adjacent free cards in the machine's own card order."""
    free_set = set(free)
    best: list[str] | None = None
    run: list[str] = []
    for card in [*order, None]:
        if card is not None and card in free_set:
            run.append(card)
            continue
        if len(run) >= count and (best is None or len(run) < len(best)):
            best = list(run)
        run = []
    return best[:count] if best else None


def _allocate(state: dict[str, Any], count: int, ports_per_machine: int) -> dict[str, Any] | None:
    """为 count 张卡做分配计划：优先单机连续卡，否则单机任意卡，最后才跨机拆分。做法：先在各机器上找连续空闲段做 best fit，找不到就挑单机够用的，再不行按空闲数从多到少跨机凑；随后在每台选中机器的端口范围内挑出未用端口，任一步凑不齐就返回 None。

    Plan `count` cards: one machine with adjacent cards if possible, else any cards.

    Returns None when the pool cannot satisfy the request right now.
    """
    free_by_machine = {name: _free_cards(state, name) for name in state["machines"]}

    adjacent: list[tuple[int, str, list[str]]] = []
    for name, info in state["machines"].items():
        pick = _contiguous_pick(info.get("cards") or [], free_by_machine[name], count)
        if pick:
            adjacent.append((len(free_by_machine[name]), name, pick))
    if adjacent:
        # Best fit: keep the larger free blocks for bigger requests.
        adjacent.sort(key=lambda item: (item[0], item[1]))
        chosen = {adjacent[0][1]: adjacent[0][2]}
        contiguous = True
    else:
        single_machine = sorted((len(free), name) for name, free in free_by_machine.items() if len(free) >= count)
        if single_machine:
            name = single_machine[0][1]
            chosen = {name: free_by_machine[name][:count]}
        else:
            chosen = {}
            remaining = count
            for name in sorted(free_by_machine, key=lambda item: (-len(free_by_machine[item]), item)):
                take = free_by_machine[name][:remaining]
                if take:
                    chosen[name] = take
                    remaining -= len(take)
                if remaining <= 0:
                    break
            if remaining > 0:
                return None
        contiguous = False

    ports: dict[str, list[int]] = {}
    for name in chosen:
        used = _used_ports(state, name)
        start, end = int(state["ports"]["start"]), int(state["ports"]["end"])
        picked: list[int] = []
        port = start
        while len(picked) < ports_per_machine and port <= end:
            if port not in used:
                picked.append(port)
            port += 1
        if len(picked) < ports_per_machine:
            return None
        ports[name] = picked
    return {"cards": chosen, "ports": ports, "contiguous": contiguous, "split": len(chosen) > 1}


def pool_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    """生成资源池快照：每台机器的可用卡与空闲卡、总容量、队列和活动分配。"""
    machines = []
    for name, info in state["machines"].items():
        free = _free_cards(state, name)
        machines.append(
            {"name": name, "usable": len(info.get("available") or []), "free": free, "free_count": len(free)}
        )
    return {
        "initialized": bool(state.get("initialized")),
        "machines": machines,
        "capacity": _capacity(state),
        "total_free": sum(item["free_count"] for item in machines),
        "queue": [
            {"request_id": item["request_id"], "exp_id": item.get("exp_id", ""), "cards": item["cards"]}
            for item in state["queue"]
        ],
        "allocations": [
            {
                "alloc_id": item["alloc_id"],
                "exp_id": item.get("exp_id", ""),
                "requester": item.get("requester", ""),
                "cards": item.get("cards", {}),
                "ports": item.get("ports", {}),
            }
            for item in _active_allocations(state)
        ],
    }


# ----------------------------------------------------------------------
# Operations (each runs under the pool lock)
# ----------------------------------------------------------------------


def update_pool(state: dict[str, Any], machines_raw: Any, ports_raw: Any) -> dict[str, Any]:
    """用用户给的最新机器与端口快照替换资源池，保留已有分配与队列。做法：校验并重建 machines 和 ports，把持有已不可用卡的分配标成 revoked 并记录丢失的卡，再把排队请求里超过总容量的拒绝掉，返回变更摘要。

    Replace the pool with the user's current snapshot; keep allocations and queue."""
    if not isinstance(machines_raw, list) or not machines_raw:
        raise ResourceError("resource.update requires a non-empty machines list")
    machines: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(machines_raw):
        if not isinstance(item, dict):
            raise ResourceError(f"machines[{index}] must be an object")
        name = str(item.get("name") or item.get("server") or "").strip()
        if not name:
            raise ResourceError(f"machines[{index}] requires name (or server)")
        cards = _normalize_cards(item.get("cards"), name)
        unavailable = {str(card).strip() for card in (item.get("unavailable") or []) if str(card).strip()}
        machines[name] = {"cards": cards, "available": [card for card in cards if card not in unavailable]}
    state["machines"] = machines
    state["initialized"] = True

    if ports_raw is not None:
        if not isinstance(ports_raw, dict):
            raise ResourceError("ports must be an object with start/end")
        start = int(ports_raw.get("start", state["ports"]["start"]))
        end = int(ports_raw.get("end", state["ports"]["end"]))
        if start < 1 or end < start:
            raise ResourceError("ports.start must be >= 1 and ports.end must be >= ports.start")
        state["ports"] = {"start": start, "end": end}

    # Allocations holding cards that are no longer usable are revoked, not silently kept.
    revoked: list[dict[str, Any]] = []
    for allocation in list(state["allocations"].values()):
        if allocation.get("state") != "active":
            continue
        lost: dict[str, list[str]] = {}
        for machine, cards in (allocation.get("cards") or {}).items():
            usable = set((machines.get(machine) or {}).get("available") or [])
            missing = [card for card in cards if card not in usable]
            if missing:
                lost[machine] = missing
        if lost:
            allocation["state"] = "revoked"
            allocation["revoked_at"] = utc_now()
            allocation["revoked_cards"] = lost
            revoked.append(
                {
                    "alloc_id": allocation["alloc_id"],
                    "request_id": allocation.get("request_id", ""),
                    "exp_id": allocation.get("exp_id", ""),
                    "requester": allocation.get("requester", ""),
                    "lost_cards": lost,
                }
            )

    # Queued requests that can never be satisfied now are answered instead of left waiting.
    capacity = _capacity(state)
    denied: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for request in state["queue"]:
        if int(request["cards"]) > capacity:
            denied.append({**request, "reason": "exceeds_capacity"})
        else:
            kept.append(request)
    state["queue"] = kept

    return {
        "machines": [{"name": name, "usable": len(info["available"])} for name, info in machines.items()],
        "capacity": capacity,
        "revoked": revoked,
        "denied_requests": denied,
    }


def _register(state: dict[str, Any], request: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """把一份分配计划登记成 active 分配并写入状态，返回该分配。"""
    allocation = {
        "alloc_id": new_id("alloc"),
        "request_id": request["request_id"],
        "requester": request.get("requester", ""),
        "exp_id": request.get("exp_id", ""),
        "purpose": request.get("purpose", ""),
        "cards": plan["cards"],
        "ports": plan["ports"],
        "contiguous": plan["contiguous"],
        "split": plan["split"],
        "state": "active",
        "created_at": utc_now(),
    }
    allocation["card_count"] = sum(len(cards) for cards in plan["cards"].values())
    state["allocations"][allocation["alloc_id"]] = allocation
    return allocation


def _enqueue(
    state: dict[str, Any], *, requester: str, exp_id: str, purpose: str, cards: int, ports_per_machine: int
) -> dict[str, Any]:
    """把一个等卡请求追加到队列尾部并返回排队结果。"""
    request_id = new_id("resreq")
    state["queue"].append(
        {
            "request_id": request_id,
            "requester": requester,
            "exp_id": exp_id,
            "purpose": purpose,
            "cards": cards,
            "ports_per_machine": ports_per_machine,
            "created_at": utc_now(),
        }
    )
    return {"status": "queued", "request_id": request_id, "position": len(state["queue"]), "cards": cards}


def handle_apply(state: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """处理 resource.apply：能分配就立刻分配，否则按 wait 决定排队还是拒绝。做法：先确认资源池已初始化并按 exp_id 做幂等检查，再校验容量与队列，队列非空时新请求只能排到队尾或拒绝；最后用 _allocate 出计划，成功登记分配，失败按 wait 入队或拒绝。"""
    requester = str(payload.get("requester") or "").strip()
    if not requester:
        raise ResourceError("resource.apply requires requester")
    exp_id = str(payload.get("exp_id") or "").strip()
    purpose = str(payload.get("purpose") or "").strip()
    cards = _positive_int(payload.get("cards"), "cards")
    wait = bool(payload.get("wait", False))
    ports_per_machine = _positive_int(payload.get("ports_per_machine", 1), "ports_per_machine")

    if not state.get("initialized"):
        return {"status": "denied", "reason": "pool_not_initialized", "pool": pool_snapshot(state)}

    # Re-asking for the same experiment returns its existing answer instead of double-booking.
    for allocation in _active_allocations(state):
        if exp_id and allocation.get("exp_id") == exp_id:
            return {"status": "granted", "allocation": allocation, "note": "already_allocated"}
    for index, request in enumerate(state["queue"]):
        if exp_id and request.get("exp_id") == exp_id:
            return {"status": "queued", "request_id": request["request_id"], "position": index + 1, "cards": request["cards"]}

    if cards > _capacity(state):
        return {"status": "denied", "reason": "exceeds_capacity", "cards": cards, "pool": pool_snapshot(state)}

    # Someone is already waiting: a new request goes behind it, never past it.
    if state["queue"]:
        if wait:
            return _enqueue(
                state, requester=requester, exp_id=exp_id, purpose=purpose, cards=cards, ports_per_machine=ports_per_machine
            )
        return {"status": "denied", "reason": "queue_ahead", "pool": pool_snapshot(state)}

    plan = _allocate(state, cards, ports_per_machine)
    if plan is None:
        if wait:
            return _enqueue(
                state, requester=requester, exp_id=exp_id, purpose=purpose, cards=cards, ports_per_machine=ports_per_machine
            )
        return {"status": "denied", "reason": "insufficient_free", "pool": pool_snapshot(state)}

    allocation = _register(
        state,
        {"request_id": new_id("resreq"), "requester": requester, "exp_id": exp_id, "purpose": purpose},
        plan,
    )
    return {"status": "granted", "allocation": allocation}


def handle_query(state: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """处理 resource.query：查询某个请求或实验的分配状态，并给队首请求发放卡。做法：先找活动分配，再在队列里定位请求；队首请求若容量与空闲卡允许就出队并登记分配，否则继续排队；最后回落到历史分配的状态。"""
    request_id = str(payload.get("request_id") or "").strip()
    exp_id = str(payload.get("exp_id") or "").strip()
    if not request_id and not exp_id:
        raise ResourceError("resource.query requires request_id or exp_id")

    def matches(item: dict[str, Any]) -> bool:
        """判断一条分配或排队请求是否就是这次查询要找的那一个。"""
        if request_id:
            return item.get("request_id") == request_id or item.get("alloc_id") == request_id
        return item.get("exp_id") == exp_id

    for allocation in _active_allocations(state):
        if matches(allocation):
            return {"status": "granted", "allocation": allocation}

    for index, request in enumerate(state["queue"]):
        key = request["request_id"] if request_id else request.get("exp_id")
        if (request_id and key == request_id) or (not request_id and key == exp_id):
            if index != 0:
                return {"status": "queued", "request_id": request["request_id"], "position": index + 1, "cards": request["cards"]}
            # Head of the queue: grant as soon as the pool can satisfy it.
            if int(request["cards"]) > _capacity(state):
                state["queue"].pop(0)
                return {
                    "status": "denied",
                    "request_id": request["request_id"],
                    "reason": "exceeds_capacity",
                    "pool": pool_snapshot(state),
                }
            plan = _allocate(state, int(request["cards"]), int(request.get("ports_per_machine", 1)))
            if plan is None:
                return {"status": "queued", "request_id": request["request_id"], "position": 1, "cards": request["cards"]}
            state["queue"].pop(0)
            return {"status": "granted", "allocation": _register(state, request, plan)}

    for allocation in state["allocations"].values():
        if matches(allocation):
            return {"status": allocation.get("state"), "allocation": allocation}
    return {"status": "not_found"}


def handle_release(state: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """处理 resource.release：按 alloc_id、request_id 或 exp_id 释放活动分配并取消同名排队请求。做法：遍历活动分配，命中条件就标成 released；再遍历队列把命中的请求移出，返回被释放的分配与被取消的请求。"""
    alloc_id = str(payload.get("alloc_id") or "").strip()
    request_id = str(payload.get("request_id") or "").strip()
    exp_id = str(payload.get("exp_id") or "").strip()
    if not alloc_id and not request_id and not exp_id:
        raise ResourceError("resource.release requires alloc_id, request_id or exp_id")

    released: list[dict[str, Any]] = []
    for allocation in list(state["allocations"].values()):
        if allocation.get("state") != "active":
            continue
        hit = (
            (alloc_id and allocation.get("alloc_id") == alloc_id)
            or (request_id and allocation.get("request_id") == request_id)
            or (exp_id and not request_id and not alloc_id and allocation.get("exp_id") == exp_id)
        )
        if hit:
            allocation["state"] = "released"
            allocation["released_at"] = utc_now()
            released.append(allocation)

    cancelled: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for request in state["queue"]:
        hit = (request_id and request["request_id"] == request_id) or (
            exp_id and not request_id and request.get("exp_id") == exp_id
        )
        (cancelled if hit else kept).append(request)
    state["queue"] = kept
    return {"released": released, "cancelled_requests": cancelled}


# ----------------------------------------------------------------------
# Standard msg-core handler entrypoint (`rsi.flow.resource:handle`)
# ----------------------------------------------------------------------


def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    """resource 邮箱的标准消息入口：加锁读状态，按 message_type 分派到对应操作，写回状态并回执。做法：校验 workdir、拿文件锁、按类型调用 update/status/apply/query/release，操作异常包成 ModuleFailure，成功则更新时间并原子写盘、回一条 resource.result。

    Standard msg handler for the `resource` mailbox (`handlers.json` -> `rsi.flow.resource:handle`).

    Accepted message_types:
      - `resource.update`:  set/replace machines + usable cards (+ optional port range)
      - `resource.status`:  pool snapshot
      - `resource.apply`:   request cards; replies granted / queued / denied immediately
      - `resource.query`:   poll a queued request (head of queue is granted first)
      - `resource.release`: release cards of an allocation/experiment
    """
    payload = message.payload
    workdir = require_non_empty(payload, "workdir", error=PermanentMessageError)
    msg_type = message.message_type
    _state_dir(workdir).mkdir(parents=True, exist_ok=True)

    with FileLock(_lock_path(workdir)):
        state = load_state(workdir)
        try:
            if msg_type == "resource.update":
                operation, result = "update", update_pool(state, payload.get("machines"), payload.get("ports"))
            elif msg_type == "resource.status":
                operation, result = "status", {"pool": pool_snapshot(state)}
            elif msg_type == "resource.apply":
                operation, result = "apply", handle_apply(state, payload)
            elif msg_type == "resource.query":
                operation, result = "query", handle_query(state, payload)
            elif msg_type == "resource.release":
                operation, result = "release", handle_release(state, payload)
            else:
                raise PermanentMessageError(f"unsupported resource message_type: {msg_type}")
        except (ValueError, TypeError, KeyError, OSError) as error:
            raise ModuleFailure(f"{msg_type} failed: {error}") from error
        state["updated_at"] = utc_now()
        atomic_write(_state_path(workdir), json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True))

    reply = reply_envelope(
        message,
        actor="resource",
        reply_type="resource.result",
        payload={"operation": operation, "workdir": workdir, **result},
    )
    return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])
