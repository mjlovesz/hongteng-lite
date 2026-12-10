"""文件职责：定义状态、状态机基类与投给状态的七种消息，规定状态怎么换、消息怎么分派，以及离开状态时取消它留下的等待。

状态机基类：状态、状态机、消息。

职责范围（只管"状态怎么换、消息怎么分派"，不管任何具体状态的内容）：
- 管：`State`——一个状态就是"正在等的那条消息"：进入时发出它要等的请求，收到消息后决定
  去哪；`Machine`——一份落盘记录 + 状态类表，只在换状态时发消息，离开状态时取消它留下的
  等待；投给状态的七种消息；启动期自检。
- 不管：有哪些状态、每一步发什么、失败怎么收场——在 `experiment.py` / `phases.py`。

两条约定：
- 每个状态都能收到下面任何一种消息。没有为某种消息写 `on_*` 的状态，收到它就是不合法，
  基类直接报 `IllegalMessage`——不吞、不绕，也不记一条事故继续跑。
- 状态只能走到自己 `targets` 里声明过的状态，没声明就报 `IllegalTransition`。这两种错都是
  代码 bug，不是运行中的意外。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, Iterator, Protocol

from ..messages import ProtocolError
from . import waits


class IllegalMessage(ProtocolError):
    """一个状态收到了它不接受的消息。"""


class IllegalTransition(ProtocolError):
    """一个状态走到了自己没有声明的下一个状态。"""


# workflow 在信封里的 actor 名。
MODULE_ACTOR = "workflow"
# 实验状态机的终态名。run 的终态是 STOPPED / FAILED，由收场逻辑直接落在 stage 上。
DONE = "done"


# ----------------------------------------------------------------------
# 投给状态的消息（动作）
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    """等的那条消息回来了。payload 已按定义校验过。"""

    kind: ClassVar[str] = "reply"
    message: str  # 哪条消息的回执（定义名）
    payload: dict[str, Any]


@dataclass(frozen=True)
class Failed:
    """这一步失败了：模块失败回执、回执不合规、任务失败、重试用尽。"""

    kind: ClassVar[str] = "failed"
    error: str
    error_type: str = ""
    source: str = ""


@dataclass(frozen=True)
class Cancelled:
    """任务被协调方取消了。"""

    kind: ClassVar[str] = "cancelled"
    reason: str


@dataclass(frozen=True)
class Aborted:
    """被中止：人中止了实验、run 停止、分到的卡被回收。"""

    kind: ClassVar[str] = "aborted"
    reason: str


@dataclass(frozen=True)
class TimedOut:
    """等到期限也没有回音，重试已经用完。"""

    kind: ClassVar[str] = "timed_out"
    error: str
    attempts: int


@dataclass(frozen=True)
class Woken:
    """driver 的定时唤醒。"""

    kind: ClassVar[str] = "woken"
    reason: str
    force: bool = False


@dataclass(frozen=True)
class ExperimentFinished:
    """某个实验走到了头（成功、失败、被中止都算）。"""

    kind: ClassVar[str] = "experiment_finished"
    exp_id: str


Message = Reply | Failed | Cancelled | Aborted | TimedOut | Woken | ExperimentFinished


class Context(Protocol):
    """状态机能用的全部出口。状态类只认这个接口，不碰 engine 的私有方法。"""

    state: dict[str, Any]

    def running(self, machine: "Machine") -> Any:
        """告诉 ctx 现在处在哪台状态机里：期间发出的消息就算它发的、由它等回执。"""
        ...


# ----------------------------------------------------------------------
# 状态
# ----------------------------------------------------------------------


class State:
    """一个状态。子类写三样：`name` / `label` / `targets`，进入时发什么，每种消息怎么处理。

    - `enter`：进入这个状态时做的事，就是发出它要等的那条请求（`ctx.send`）。返回 None 表示
      停在这里等回执；返回一个状态名表示不在这一步停留，直接进下一个状态。
    - `on_<消息种类>`：这个状态接受这种消息，返回下一个状态名；返回 None 表示留在原地；
      返回自己这个名字表示重新进入本状态（例如任务被取消后重新下发）。没写的种类，收到就报错。
    """

    name: ClassVar[str] = ""
    label: ClassVar[str] = ""
    targets: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, machine: Machine) -> None:
        """记下所属的状态机，并直接引用它的落盘记录。"""
        self.machine = machine
        self.record = machine.record

    @property
    def owner(self) -> str:
        """谁在等回执：`waits.RUN` 或某个实验编号。"""
        return self.machine.owner

    def enter(self, ctx: Context) -> str | None:
        """进入这个状态时做的事；基类默认什么都不做，停在原地等消息。"""
        return None

    def _refuse(self, message: Message) -> None:
        """这个状态不接受这种消息：直接报 IllegalMessage，不吞不绕。"""
        raise IllegalMessage(f"状态「{self.label}」（{self.owner}/{self.name}）不接受 {message.kind} 消息")

    def on_reply(self, ctx: Context, message: Reply) -> str | None:
        """这个状态不处理回执消息；子类要处理就覆盖它。"""
        self._refuse(message)

    def on_failed(self, ctx: Context, message: Failed) -> str | None:
        """这个状态不处理失败消息；子类要处理就覆盖它。"""
        self._refuse(message)

    def on_cancelled(self, ctx: Context, message: Cancelled) -> str | None:
        """这个状态不处理取消消息；子类要处理就覆盖它。"""
        self._refuse(message)

    def on_aborted(self, ctx: Context, message: Aborted) -> str | None:
        """这个状态不处理中止消息；子类要处理就覆盖它。"""
        self._refuse(message)

    def on_timed_out(self, ctx: Context, message: TimedOut) -> str | None:
        """这个状态不处理超时消息；子类要处理就覆盖它。"""
        self._refuse(message)

    def on_woken(self, ctx: Context, message: Woken) -> str | None:
        """这个状态不处理定时唤醒；子类要处理就覆盖它。"""
        self._refuse(message)

    def on_experiment_finished(self, ctx: Context, message: ExperimentFinished) -> str | None:
        """这个状态不处理实验结束通知；子类要处理就覆盖它。"""
        self._refuse(message)

    def handle(self, ctx: Context, message: Message) -> str | None:
        """把一条消息交给这个状态：按消息种类分派到对应的 `on_*`。"""
        return getattr(self, f"on_{message.kind}")(ctx, message)


# 进入一个状态后不停地"不停留、直接去下一个"的次数上限；超过说明图里有环。
MAX_HOPS = 20


# ----------------------------------------------------------------------
# 状态机
# ----------------------------------------------------------------------


class Machine:
    """一台状态机：一份落盘记录 + 它的状态类表。

    当前状态存在记录的 `key` 里（实验是 `step`，run 是 `stage`）。只有 `goto` 会改它，
    也只有在 `goto` 里（通过状态的 `enter`）才会发消息；离开一个状态时，它发出的那条
    请求如果还没回音，就在这里取消。
    """

    states: ClassVar[dict[str, type[State]]] = {}
    key: ClassVar[str] = ""
    initial: ClassVar[str] = ""
    # 走到这里就走到头了，不再收消息。可以不止一个（run 有 STOPPED 与 FAILED 两个终点）。
    terminals: ClassVar[frozenset[str]] = frozenset()
    # 每个非终点状态都能直接走到的状态，不必在每个状态里重复声明
    # （run 的任何阶段都可能被叫停、或因这一步失败而结束 → STOPPING）。
    common_targets: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, record: dict[str, Any]) -> None:
        """记下要操作的那份落盘记录（当前状态也存在它里面）。"""
        self.record = record

    @property
    def owner(self) -> str:
        """谁在等回执：`waits.RUN` 或某个实验编号。"""
        raise NotImplementedError

    @property
    def current(self) -> str:
        """当前状态名：从记录的 `key` 字段读，还没进入过状态就是空串。"""
        return str(self.record.get(self.key) or "")

    @classmethod
    def exits(cls, state_cls: type[State]) -> frozenset[str]:
        """一个状态声明过的全部出边：它自己的目标，加上这台机器的公共出边。"""
        return state_cls.targets | cls.common_targets

    def start(self, ctx: Context) -> None:
        """第一次进入初始状态。"""
        self._goto(ctx, self.initial, allowed=None)

    def goto(self, ctx: Context, name: str) -> None:
        """从外部把这台机器放到某个状态（不经由当前状态的出边）。"""
        self._goto(ctx, name, allowed=None)

    def deliver(self, ctx: Context, message: Message) -> None:
        """把一条消息交给当前状态；它要是换了状态，这里一路推进到它停下来等消息为止。做法：先取当前状态的类并拒绝终态，再在 `running` 里调用 `handle`，返回的下一个状态交给 `_goto`（返回自己这个名字时不算出边、不受 `targets` 限制）。"""
        name = self.current
        cls = self.states.get(name)
        if cls is None or name in self.terminals:
            raise IllegalMessage(f"{self.owner} 处于 {name!r}，不能再收 {message.kind} 消息")
        state = cls(self)
        with ctx.running(self):
            next_state = state.handle(ctx, message)
        if next_state is not None:
            # 返回自己这个名字＝重新进入本状态，不算一条出边。
            self._goto(ctx, next_state, allowed=None if next_state == name else self.exits(cls))

    def _goto(self, ctx: Context, name: str, allowed: frozenset[str] | None) -> None:
        """把机器移到目标状态，并一路推进到某个状态停下来等消息为止。做法：循环校验目标已登记且属于允许的出边，离开旧状态、写入新状态名、刷新派生字段，到终态就收尾返回，否则进入该状态执行 `enter`，它返回下一个状态就继续（连续停留超过 MAX_HOPS 判定图里有环）。"""
        hops = 0
        while True:
            if name not in self.states and name not in self.terminals:
                raise IllegalTransition(f"{self.owner} 没有状态 {name!r}")
            if allowed is not None and name not in allowed:
                raise IllegalTransition(f"{self.owner}/{self.current} 不能走到 {name!r}：没有声明这条出边")
            self.leave(ctx)
            self.record[self.key] = name
            self.entered(ctx)
            if name in self.terminals:
                self.finished(ctx)
                return
            cls = self.states[name]
            state = cls(self)
            with ctx.running(self):
                next_state = state.enter(ctx)
            hops += 1
            if hops > MAX_HOPS:
                raise ProtocolError(f"{self.owner} 进入状态后连续 {hops} 次不停留，图里有环")
            if next_state is None:
                return
            allowed = self.exits(cls)
            name = next_state

    def leave(self, ctx: Context) -> None:
        """离开当前状态：它发出的、还没回音的请求在这里取消。"""
        waits.abandon_bound(ctx, self.owner)

    def entered(self, ctx: Context) -> None:
        """子类钩子：换到一个状态后刷新派生字段。"""

    def finished(self, ctx: Context) -> None:
        """子类钩子：走到终态。"""


@contextmanager
def running(ctx: Any, machine: Machine) -> Iterator[None]:
    """临时把 ctx 当前所在的状态机设成 machine，退出时恢复原值：期间发出的消息就算这台机器发的、由它等回执。"""
    prev = getattr(ctx, "_machine", None)
    ctx._machine = machine
    try:
        yield
    finally:
        ctx._machine = prev


# ----------------------------------------------------------------------
# 启动期自检：把"图有洞"变成一导入就报错
# ----------------------------------------------------------------------


def self_check(machine: type[Machine]) -> list[str]:
    """返回问题清单；有问题的状态机不允许启动。只查声明，实现由测试逐个状态跑一遍。做法：逐项检查记录键、注册表键与类名、label、每条出边是否已登记或属于终态、初始状态是否登记，再从初始状态做一次可达性遍历，找出走不到的状态。"""
    problems: list[str] = []
    states = machine.states
    if not machine.key:
        problems.append(f"{machine.__name__} 没有指定记录当前状态的键")
    for name, cls in states.items():
        if cls.name != name:
            problems.append(f"{machine.__name__}: 注册表键 {name!r} 与类的 name {cls.name!r} 不一致")
        if not cls.label:
            problems.append(f"{machine.__name__}: 状态 {name} 缺中文名 label")
        for target in machine.exits(cls):
            if target not in machine.terminals and target not in states:
                problems.append(f"{machine.__name__}: 状态 {name} 的目标 {target!r} 不是已登记的状态")
    if machine.initial not in states:
        problems.append(f"{machine.__name__}: 初始状态 {machine.initial!r} 没有登记")
    reachable: set[str] = set()
    frontier = [name for name in states if name == machine.initial]
    while frontier:
        name = frontier.pop()
        if name in reachable:
            continue
        reachable.add(name)
        frontier.extend(target for target in machine.exits(states[name]) if target in states)
    for name in states:
        if name not in reachable:
            problems.append(f"{machine.__name__}: 状态 {name} 从初始状态走不到")
    return problems


def check_or_raise(machine: type[Machine]) -> None:
    """跑一遍自检，有问题就抛 ProtocolError，把问题清单逐条列出来。"""
    problems = self_check(machine)
    if problems:
        raise ProtocolError("状态机自检未通过：\n- " + "\n- ".join(problems))
