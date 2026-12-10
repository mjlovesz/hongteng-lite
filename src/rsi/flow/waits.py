"""文件职责：在途等待登记簿，负责记录每条请求谁在等、等到什么时候、回执谁来接，并提供认领、取消、期限与排队位次的计算。

在途等待登记簿：workflow 每发出一条请求，就记下"谁在等、等到什么时候、回执谁来接"。

职责范围（只管等待的登记 / 认领 / 取消 / 期限，不管回执内容怎么处理）：
- 管：一条等待长什么样；按 `task_id` / `call_id` 认领回执；放弃一条等待（agent 任务还要通知
  协调者停下 subAgent）；查询"还有没有阻塞流程的等待"；结束时把等待收成一条小记录；
  模块调用在邮箱里排在第几位（一个邮箱一次只处理一条消息）。
- 不管：回执来了流程怎么走（状态类）、超时之后算谁失败、要不要重发（engine）。

一条等待（`state["waits"][id]`）：

    id               task_id（agent / human）或 call_id（module），回执按它认领
    kind             agent | human | module
    message          哪条消息的定义名；message_type 是线上信封里的类型
    owner            谁在等：`RUN` 或某个实验编号
    on_reply         不挂在状态上的 run 级调用：回执由哪个处理函数接（engine 的 RUN_CALLS 的键）
    state            pending | answered | cancelled | expired
    bound            是否随所属状态的离开而取消（在状态的 enter 里发出的就是）
    gating           是否阻塞流程：run 收场要等它回音（外环的调用不阻塞）
    interruptible    agent 任务：放弃时是否通知协调者（收尾任务不中止）
    sent             发出的那条消息（重发、取消时要用）
    state_version    agent / human：发出时的 state_version，回执必须一致
    spec / io_spec   agent / human：下发时的定义快照，回执按它校验
    attempts / max_attempts / resend_on_timeout / sent_at / deadline
    step             发出时 owner 所在的状态（事故里说明"哪一步"）
    label            额外标记（eval.prof：single / multi）
    cancel_sent      是否已经发过 control.cancel
    late_replies     结束之后又来了几条迟到回执（只记一笔，不报错）
    recipient / send_seq   module：发往哪个邮箱、这次 run 第几次往模块发消息（重发另算一次），
                     用来算它在邮箱里排在第几位

一条等待结束（answered / cancelled / expired）后不删：留下一条小记录，这样迟到的回执能被
认出来是"已经不等了的那条"，而不是"没人等过的消息"。
"""

from __future__ import annotations

from typing import Any

RUN = "run"

AGENT = "agent"
HUMAN = "human"
MODULE = "module"

PENDING = "pending"
ANSWERED = "answered"
CANCELLED = "cancelled"
EXPIRED = "expired"

# 结束后要丢掉的大字段：留下 id 和结论就够了。
_HEAVY = ("sent", "spec", "io_spec")


def new_wait(
    *,
    wait_id: str,
    kind: str,
    sent: dict[str, Any],
    now: float,
    timeout: float,
    max_attempts: int,
    **fields: Any,
) -> dict[str, Any]:
    """一条新的在途等待：每种等待都一样的几项在这里定，随消息种类不同的由发出方给（见文件头）。"""
    wait: dict[str, Any] = {
        "id": wait_id,
        "kind": kind,
        "message": "",
        "message_type": "",
        "owner": RUN,
        "on_reply": None,
        "state": PENDING,
        "bound": False,
        "gating": True,
        "outer": False,
        "interruptible": False,
        "sent": sent,
        "attempts": 1,
        "max_attempts": max_attempts,
        "sent_at": now,
        "timeout_seconds": timeout,
        "deadline": now + timeout if timeout > 0 else 0.0,
        "step": None,
        "label": None,
        "cancel_sent": False,
    }
    wait.update(fields)
    return wait


def add(state: dict[str, Any], wait: dict[str, Any]) -> None:
    """把一条等待登记进状态里的等待表，键是它的 id。"""
    state.setdefault("waits", {})[wait["id"]] = wait


def get(state: dict[str, Any], wait_id: str | None) -> dict[str, Any] | None:
    """按 id 从等待表里取一条等待；id 为空或查不到就返回 None。"""
    if not wait_id:
        return None
    return (state.get("waits") or {}).get(str(wait_id))


def pending(
    state: dict[str, Any],
    *,
    owner: str | None = None,
    kind: str | None = None,
    message: str | None = None,
) -> list[dict[str, Any]]:
    """还在等回音的等待，按发出的先后。返回的是登记簿里的那几条本尊。做法：从等待表里筛出 state 为 pending 的条目，再按 owner / kind / message 三个可选条件逐个过滤。

    处理过程中可能发出新的等待，所以调用方要先把这张表取出来再逐条处理，不要边遍历边发。
    """
    return [
        wait
        for wait in (state.get("waits") or {}).values()
        if wait.get("state") == PENDING
        and (owner is None or wait.get("owner") == owner)
        and (kind is None or wait.get("kind") == kind)
        and (message is None or wait.get("message") == message)
    ]


def blocking(state: dict[str, Any]) -> list[dict[str, Any]]:
    """阻塞流程的等待：run 收场要等它们回音。"""
    return [wait for wait in pending(state) if wait.get("gating")]


def is_live(wait: dict[str, Any] | None) -> bool:
    """这条等待是否还在等回音（存在且状态是 pending）。"""
    return bool(wait) and wait.get("state") == PENDING


def queued_ahead(state: dict[str, Any], wait: dict[str, Any]) -> int:
    """模块调用：发往同一个邮箱、比它先发出、还在等回音的调用有几条。

    一个邮箱一次只处理一条消息，先发的先处理：排在它前面的每一条都可能占满一个期限，所以它的
    期限不能从发出时算起，要从"轮到它"算起。
    """
    recipient, sequence = wait.get("recipient"), int(wait.get("send_seq") or 0)
    return sum(
        1
        for other in pending(state, kind=MODULE)
        if other is not wait and other.get("recipient") == recipient and int(other.get("send_seq") or 0) < sequence
    )


def moved_up(state: dict[str, Any], wait: dict[str, Any], *, now: float) -> None:
    """邮箱处理完了一条调用：排在它后面的每一条都往前挪了，期限从现在重新算（只提前，不推后）。

    只在邮箱真的处理完了那条消息（回执到了）时调用。超时、取消都不算：消息撤不回来，还占着
    它的位置。
    """
    sequence, recipient = int(wait.get("send_seq") or 0), wait.get("recipient")
    behind = sorted(
        (
            other
            for other in pending(state, kind=MODULE)
            if other.get("recipient") == recipient and int(other.get("send_seq") or 0) > sequence
        ),
        key=lambda other: int(other["send_seq"]),
    )
    for place, other in enumerate(behind, start=1):
        reached = now + float(other.get("timeout_seconds") or 0.0) * place
        if reached < float(other["deadline"]):
            other["deadline"] = reached


def finish(state: dict[str, Any], wait: dict[str, Any], how: str) -> None:
    """一条等待结束了：留下结论，丢掉大字段。"""
    wait["state"] = how
    for key in _HEAVY:
        wait.pop(key, None)


def note_late(wait: dict[str, Any]) -> int:
    """结束之后又来了回执：记一笔，不报错。"""
    wait["late_replies"] = int(wait.get("late_replies") or 0) + 1
    return wait["late_replies"]


def _ask_to_cancel(ctx: Any, wait: dict[str, Any], reason: str) -> None:
    """给协调者发一条 `control.cancel`，让它停下这个 agent 任务，并把等待标记成已发过取消。"""
    wait["cancel_sent"] = True
    ctx.send("control.cancel", {"reason": reason, "original_action": wait["sent"]}, task_id=wait["id"])


def abandon(ctx: Any, wait: dict[str, Any], *, reason: str = "") -> None:
    """放弃一条还在等的等待。

    agent 任务如果声明了可以中止，会先发 `control.cancel` 让协调者停下 subAgent；然后这条等待
    立刻算结束，对方迟来的回执按"迟到"处理（run 收场后 `control.stop` 会让协调者关闭全部实例，
    所以不必在这里等取消的确认）。模块调用撤不回来、问人的事没法取消，同样只是不再等。
    """
    if not is_live(wait):
        return
    if wait["kind"] == AGENT and wait.get("interruptible") and not wait.get("cancel_sent"):
        _ask_to_cancel(ctx, wait, reason or "这一步已经不等它的回执了")
    finish(ctx.state, wait, CANCELLED)


def abandon_bound(ctx: Any, owner: str) -> None:
    """某个 owner 换状态了：它在当前状态里发出的、还没回音的等待全部放弃。"""
    for wait in pending(ctx.state, owner=owner):
        if wait.get("bound"):
            abandon(ctx, wait)


def abandon_run_waits(ctx: Any) -> None:
    """run 收场：run 名下还在等的阻塞型等待全部放弃（挂在阶段上的，在离开阶段时已经放弃了）。

    外环的调用不阻塞内环，也不跟着 run 一起停：它们的回执之后照常处理。
    """
    for wait in blocking(ctx.state):
        if wait["owner"] == RUN:
            abandon(ctx, wait, reason="run 正在结束")
