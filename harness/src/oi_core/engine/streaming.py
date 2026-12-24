"""E1 流式内核：事件流驱动、有界背压、增量响应装配、流式工具执行与墓碑。

设计边界：
- 不改变 ``AgentRuntime.run()`` 的同步线程底座。``RunEventStream`` 用后台线程跑
  同步 run，把 ``RuntimeEvent`` 经 ``BoundedEventFeed`` 交给逐事件消费者；
  消费者停拉即暂停（信用窗口耗尽后生产端阻塞），恢复即可继续，取消走
  ``runtime.cancel_event``。
- ``BoundedEventFeed`` 实现 Cherry ThreadFeed 等价的有界投递：超过容量时丢弃
  最旧非关键帧并投递 ``gap`` 信号，达到硬上限时以 ``overflow``/``source_lost``
  关闭，关键帧永不丢弃。信用窗口（credit window）是拉式背压。
- ``StreamingToolExecutor`` 实现流式工具执行四阶段
  ``queued -> executing -> completed -> yielded``，结果按请求顺序 yield；进度
  即时旁路；``discard``/``discard_unyielded`` 产生墓碑，被废弃调用的结果永不
  进入模型消息。
- ``IncrementalResponseAssembler`` 消费文本/推理/工具参数增量，参数 JSON 收齐
  即解析并按工具规格校验，校验通过即产出 ``ToolCall``，供安全工具输入完整
  即起跑。

对应形式化模型（harness/verification/specs）：
  EventStreamLifecycle.tla   —— A1 创建/运行/暂停/恢复/取消/结束
  BackpressureFeed.tla       —— A12 有界队列、gap、overflow、信用背压
  StreamingToolExecutor.tla  —— A10/A16 四阶段与墓碑不泄漏
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterator, Mapping, Sequence

from ..contracts import (
    ModelEvent,
    ProtocolError,
    RunResult,
    RuntimeEvent,
    ToolCall,
    ToolResult,
)
from ..observability.event_policy import must_flush
from ..tools._core import ToolSpec, validate_spec_call

# 流式事件中必须送达消费者的关键类型：运行终态/错误/审批/预算类。
# 先看 observability.event_policy 的关键清单，再兜底运行结束标记。
_EXTRA_CRITICAL_KINDS: frozenset[str] = frozenset({
    "run_summary", "model_blocked", "run_stopped",
    "message_tombstoned", "message_committed", "tool_batch_summary",
})


def is_critical_stream_event(event: Any) -> bool:
    """RuntimeEvent 是否属于不可丢弃的关键帧；非 RuntimeEvent 默认非关键。"""
    kind = getattr(event, "kind", "")
    if not isinstance(kind, str) or not kind:
        return False
    return must_flush(kind) or kind in _EXTRA_CRITICAL_KINDS


# ── A12：有界事件流与背压 ────────────────────────────────────────────────────


@dataclass(frozen=True)
class FeedSignal:
    """投递流中的带内信号：gap / overflow / closed。"""

    kind: str
    dropped: int = 0
    capacity: int = 0
    pending: int = 0
    reason: str = ""

    def __post_init__(self) -> None:
        if self.kind not in {"gap", "overflow", "closed"}:
            raise ProtocolError("feed signal kind must be gap, overflow or closed")
        for name in ("dropped", "capacity", "pending"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ProtocolError(f"feed signal {name} must be a non-negative integer")
        if not isinstance(self.reason, str):
            raise ProtocolError("feed signal reason must be text")


@dataclass(frozen=True)
class FeedStats:
    published: int = 0
    taken: int = 0
    dropped: int = 0
    gaps: int = 0
    overflowed: bool = False
    closed: bool = False
    backpressure_waits: int = 0
    timed_out: int = 0


@dataclass
class _FeedEntry:
    item: Any
    critical: bool = False
    is_signal: bool = False


class BoundedEventFeed:
    """有界、带信用背压的事件投递队列。

    生产端两条路径：
    - ``publish(..., block=False)``：不等待。队列已满时丢弃最旧的非关键帧，
      并在后续投递前插入一条 ``gap`` 信号记录丢弃数；达到硬上限时清空
      非关键帧、追加 ``overflow`` 信号并以 ``source_lost`` 关闭。
    - ``publish(..., block=True)``：等待信用额度（消费者每取走一帧归还一个
      信用），用来把慢消费者/暂停消费者的压力传回生产端。等待可被关闭或
      ``abort_check`` 唤醒；``timeout`` 到点返回 ``backpressure_timeout``。

    关键帧（``critical=True``）在任何路径下都不丢弃：非阻塞路径满时跳过
    淘汰循环继续追加，超过硬上限触发 overflow 时保留关键帧。
    """

    def __init__(self, capacity: int = 100, hard_limit: int = 1000,
                 credit_window: int = 32, *,
                 critical: Callable[[Any], bool] | None = None,
                 abort_check: Callable[[], bool] | None = None) -> None:
        for name, value in (("capacity", capacity), ("hard_limit", hard_limit),
                            ("credit_window", credit_window)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if hard_limit < capacity:
            raise ValueError("hard_limit must be greater than or equal to capacity")
        if credit_window > capacity:
            raise ValueError("credit_window must not exceed capacity")
        if critical is not None and not callable(critical):
            raise TypeError("critical must be callable or None")
        if abort_check is not None and not callable(abort_check):
            raise TypeError("abort_check must be callable or None")
        self._capacity = capacity
        self._hard_limit = hard_limit
        self._credit_window = credit_window
        self._critical = critical
        self._abort_check = abort_check
        self._items: deque[_FeedEntry] = deque()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._paused = False
        self._credits = credit_window
        self._pending_gap = 0
        self._closed_reason: str | None = None
        self._stats = {
            "published": 0, "taken": 0, "dropped": 0, "gaps": 0,
            "overflowed": False, "closed": False,
            "backpressure_waits": 0, "timed_out": 0,
        }

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def hard_limit(self) -> int:
        return self._hard_limit

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed_reason is not None

    @property
    def close_reason(self) -> str:
        with self._lock:
            return self._closed_reason or ""

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def stats(self) -> FeedStats:
        with self._lock:
            return FeedStats(**self._stats)

    # ── 生产端 ────────────────────────────────────────────────────────────

    def publish(self, item: Any, *, critical: bool | None = None,
                block: bool = False, timeout: float | None = None) -> str:
        """投递一帧。返回 delivered / closed / aborted / backpressure_timeout。"""
        is_critical = bool(critical) if critical is not None else (
            bool(self._critical(item)) if self._critical is not None else False)
        with self._cond:
            if self._closed_reason is not None:
                return "closed"
            if block:
                waited = False
                deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
                while self._credits <= 0 and self._closed_reason is None:
                    if self._abort_check is not None and self._abort_check():
                        return "aborted"
                    waited = True
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            self._stats["timed_out"] += 1
                            self._stats["backpressure_waits"] += 1
                            return "backpressure_timeout"
                        self._cond.wait(min(0.05, remaining))
                    else:
                        self._cond.wait(0.05)
                if waited:
                    self._stats["backpressure_waits"] += 1
                if self._closed_reason is not None:
                    return "closed"
                self._credits -= 1
            outcome = self._push_locked(item, is_critical)
            self._cond.notify_all()
            return outcome

    def _push_locked(self, item: Any, critical: bool) -> str:
        self._stats["published"] += 1
        if len(self._items) >= self._capacity:
            self._evict_one_slot_locked()
        if self._pending_gap:
            pending = len(self._items)
            self._items.append(_FeedEntry(
                FeedSignal("gap", dropped=self._pending_gap,
                           capacity=self._capacity, pending=pending),
                critical=False, is_signal=True))
            self._pending_gap = 0
            self._stats["gaps"] += 1
        self._items.append(_FeedEntry(item, critical=critical))
        if len(self._items) >= self._hard_limit:
            self._overflow_locked()
            return "closed"
        return "delivered"

    def _evict_one_slot_locked(self) -> None:
        """腾出一个容量位：优先淘汰最旧可淘汰非关键数据帧，其次信号帧。"""
        for index, entry in enumerate(self._items):
            if not entry.critical and not entry.is_signal:
                del self._items[index]
                self._pending_gap += 1
                self._stats["dropped"] += 1
                return
        for index, entry in enumerate(self._items):
            if not entry.critical and entry.is_signal:
                self._pending_gap += entry.item.dropped
                del self._items[index]
                return
        # 队列全是不可淘汰的关键帧：不淘汰，交给硬上限溢出保护。

    def _overflow_locked(self) -> None:
        dropped = self._pending_gap
        newly_dropped = 0
        kept: deque[_FeedEntry] = deque()
        for entry in self._items:
            if entry.is_signal:
                # 已计入统计的丢弃数不重复计数，只汇总进 overflow 信号。
                dropped += entry.item.dropped
            elif entry.critical:
                kept.append(entry)
            else:
                dropped += 1
                newly_dropped += 1
        self._pending_gap = 0
        self._stats["dropped"] += newly_dropped
        self._stats["overflowed"] = True
        self._items = kept
        self._items.append(_FeedEntry(
            FeedSignal("overflow", dropped=dropped, capacity=self._hard_limit,
                       pending=len(kept), reason="source_lost"),
            critical=False, is_signal=True))
        self._closed_reason = "source_lost"
        self._stats["closed"] = True
        self._cond.notify_all()

    def close(self, reason: str = "closed") -> None:
        """正常关闭：排入 closed 信号，之后生产端投递返回 closed。"""
        with self._cond:
            if self._closed_reason is not None:
                return
            self._closed_reason = reason
            if self._pending_gap:
                self._items.append(_FeedEntry(
                    FeedSignal("gap", dropped=self._pending_gap,
                               capacity=self._capacity, pending=len(self._items)),
                    critical=False, is_signal=True))
                self._pending_gap = 0
            self._items.append(_FeedEntry(
                FeedSignal("closed", reason=reason, pending=len(self._items)),
                critical=False, is_signal=True))
            self._stats["closed"] = True
            self._cond.notify_all()

    # ── 消费端 ────────────────────────────────────────────────────────────

    def _pause_reads(self, paused: bool) -> None:
        # 与出队在同一把锁下，暂停超时不移除消息也不归还信用。
        with self._cond:
            self._paused = paused
            self._cond.notify_all()

    def take(self, timeout: float | None = None) -> Any | None:
        """取一帧；超时或关闭且耗尽返回 None。数据帧归还一个信用额度。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while not self._items or (self._paused and self._closed_reason is None):
                if self._closed_reason is not None:
                    return None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._cond.wait(min(0.05, remaining))
                else:
                    self._cond.wait(0.05)
            entry = self._items.popleft()
            if not entry.is_signal:
                self._stats["taken"] += 1
                self._credits = min(self._credit_window, self._credits + 1)
                self._cond.notify_all()
            return entry.item

    def drain(self) -> list[Any]:
        """非阻塞取走当前所有帧（不计信用等待），用于关闭后的收尾。"""
        out: list[Any] = []
        while True:
            item = self.take(timeout=0.0)
            if item is None:
                return out
            out.append(item)


# ── A10/A16：流式工具执行器（四阶段 + 墓碑） ─────────────────────────────────


class ToolPhase(str, Enum):
    QUEUED = "queued"
    EXECUTING = "executing"
    COMPLETED = "completed"
    YIELDED = "yielded"
    TOMBSTONED = "tombstoned"


@dataclass(frozen=True)
class StreamingProgress:
    call_id: str
    name: str
    text: str


@dataclass(frozen=True)
class TombstoneCall:
    """被废弃调用的墓碑：只用于占位与审计，永不进入模型消息。"""

    call_id: str
    name: str
    ordinal: int = 0
    reason: str = ""


@dataclass
class _StreamSlot:
    call: ToolCall
    runner: Callable[[], ToolResult]
    phase: ToolPhase = ToolPhase.QUEUED
    result: ToolResult | None = None
    future: Future | None = None
    progress: list[str] = field(default_factory=list)
    reason: str = ""
    emitted: bool = False


class StreamingToolExecutor:
    """流式工具执行器：入队即排队，输入完整的安全工具可立即起跑。

    - 槽位顺序 = 请求顺序；``poll_ready`` 只在队首槽位完成后产出，保证
      结果按请求顺序 yield。
    - ``progress`` 绕过顺序约束即刻回调（进度不等前序工具）。
    - ``discard``/``discard_unyielded`` 把未产出槽位标为墓碑并取消在途任务；
      运行结束后返回的结果若槽位已成墓碑会被丢弃，不会泄漏。
    """

    def __init__(self, *, max_workers: int = 8,
                 on_progress: Callable[[StreamingProgress], None] | None = None,
                 on_transition: Callable[[str, ToolPhase], None] | None = None,
                 cancels_siblings: Callable[[ToolCall, ToolResult], bool] | None = None
                 ) -> None:
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self._max_workers = max_workers
        self._on_progress = on_progress
        self._on_transition = on_transition
        self._cancels_siblings = cancels_siblings
        self._pool = ThreadPoolExecutor(max_workers=max_workers,
                                        thread_name_prefix="agent-stream-tool")
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._slots: dict[str, _StreamSlot] = {}
        self._order: list[str] = []
        self._ready_buffer: deque[ToolResult | TombstoneCall] = deque()
        self._sibling_cancel = threading.Event()
        self._closed = False
        self._tombstone_log: list[TombstoneCall] = []

    @property
    def sibling_cancel(self) -> threading.Event:
        """同批取消信号：副作用未知失败时置位，供执行器注入工具取消作用域。"""
        return self._sibling_cancel

    def enqueue(self, call: ToolCall, runner: Callable[[], ToolResult], *,
                start_immediately: bool = False) -> ToolPhase:
        if not isinstance(call, ToolCall):
            raise TypeError("call must be a ToolCall")
        if not callable(runner):
            raise TypeError("runner must be callable")
        with self._cond:
            if self._closed:
                raise RuntimeError("streaming tool executor is closed")
            if call.id in self._slots:
                raise ValueError(f"duplicate streaming tool call id: {call.id}")
            slot = _StreamSlot(call=call, runner=runner)
            self._slots[call.id] = slot
            self._order.append(call.id)
            phase = slot.phase
        self._notify_transition(call.id, phase)
        if start_immediately:
            self.start(call.id)
        return phase

    def start(self, call_id: str) -> bool:
        """queued -> executing；仅当槽位仍排队且未关闭时生效。"""
        with self._cond:
            slot = self._slots.get(call_id)
            if slot is None or slot.phase is not ToolPhase.QUEUED or self._closed:
                return False
            self._sibling_cancel.clear()
            slot.phase = ToolPhase.EXECUTING
            slot.future = self._pool.submit(self._run, call_id)
        self._notify_transition(call_id, ToolPhase.EXECUTING)
        return True

    def _run(self, call_id: str) -> None:
        with self._lock:
            slot = self._slots.get(call_id)
            if slot is None:
                return
            call = slot.call
            runner = slot.runner
        try:
            result = runner()
            if not isinstance(result, ToolResult):
                raise ProtocolError("streaming tool runner must return ToolResult")
        except Exception as exc:  # 执行器异常归一为失败结果，不让线程静默死掉
            result = ToolResult(
                call.id, call.name, "Error: tool execution failed", "failed",
                f"{type(exc).__name__}: {exc}"[:1000], True)
        with self._cond:
            slot = self._slots.get(call_id)
            if slot is None or slot.phase is ToolPhase.TOMBSTONED:
                return
            slot.result = result
            slot.phase = ToolPhase.COMPLETED
            if (self._cancels_siblings is not None
                    and self._cancels_siblings(slot.call, result)):
                # 同批取消：置位共享信号，运行中的兄弟经注入的取消作用域响应；
                # 仍在排队的兄弟从未起跑，由调用方按取消态收口。
                self._sibling_cancel.set()
                for other_id in self._order:
                    if other_id != call_id:
                        other = self._slots[other_id]
                        if other.phase is ToolPhase.QUEUED and other.future is not None:
                            other.future.cancel()
            self._cond.notify_all()
        self._notify_transition(call_id, ToolPhase.COMPLETED)

    def progress(self, call_id: str, text: str) -> bool:
        """执行中工具的进度旁路即时回调；非执行态忽略。"""
        if not isinstance(text, str) or not text:
            return False
        with self._lock:
            slot = self._slots.get(call_id)
            if slot is None or slot.phase is not ToolPhase.EXECUTING:
                return False
            slot.progress.append(text[:500])
            if len(slot.progress) > 100:
                del slot.progress[:-100]
            name = slot.call.name
        callback = self._on_progress
        if callback is not None:
            try:
                callback(StreamingProgress(call_id, name, text[:500]))
            except Exception:
                pass
        return True

    def poll_ready(self) -> list[ToolResult | TombstoneCall]:
        """按请求顺序产出已就绪槽位；队首未就绪则停止以保序。"""
        with self._cond:
            self._collect_ready_locked()
            out = list(self._ready_buffer)
            self._ready_buffer.clear()
            self._cond.notify_all()
        for item in out:
            if isinstance(item, ToolResult):
                self._notify_transition(item.call_id, ToolPhase.YIELDED)
        return out

    def next_ready(self, timeout: float | None = None) -> ToolResult | TombstoneCall | None:
        """等待并返回下一个按序就绪项；超时/关闭耗尽返回 None。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        item: ToolResult | TombstoneCall | None = None
        with self._cond:
            while True:
                self._collect_ready_locked()
                if self._ready_buffer:
                    item = self._ready_buffer.popleft()
                    self._cond.notify_all()
                    break
                if self._closed:
                    return None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._cond.wait(min(0.05, remaining))
                else:
                    self._cond.wait(0.05)
        if isinstance(item, ToolResult):
            self._notify_transition(item.call_id, ToolPhase.YIELDED)
        return item

    def _collect_ready_locked(self) -> None:
        """把队首连续就绪的槽位移入有界就绪缓冲，保证按请求顺序产出。"""
        for call_id in self._order:
            slot = self._slots[call_id]
            if slot.emitted:
                continue
            if slot.phase is ToolPhase.COMPLETED:
                if slot.result is None:
                    continue
                slot.phase = ToolPhase.YIELDED
                slot.emitted = True
                self._ready_buffer.append(slot.result)
            elif slot.phase is ToolPhase.TOMBSTONED:
                slot.emitted = True
                self._ready_buffer.append(TombstoneCall(
                    slot.call.id, slot.call.name, slot.call.ordinal, slot.reason))
            else:
                break
        if self._ready_buffer:
            self._cond.notify_all()

    def take_result(self, call_id: str, timeout: float | None = None) -> ToolResult | None:
        """按 call_id 等待已完成结果并标记产出；槽位被墓碑/不存在返回 None。

        与 ``next_ready`` 的区别：不要求前序槽位先产出，供工具批次按请求顺序
        自行收集已提前起跑的槽位。已被 ``next_ready``/``poll_ready`` 产出的槽位
        不会再返回第二次。
        """
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while True:
                slot = self._slots.get(call_id)
                if slot is None:
                    return None
                if slot.emitted or slot.phase is ToolPhase.TOMBSTONED:
                    return None
                if slot.phase is ToolPhase.COMPLETED:
                    if slot.result is None:
                        return None
                    slot.phase = ToolPhase.YIELDED
                    slot.emitted = True
                    result = slot.result
                    self._cond.notify_all()
                    break
                if slot.phase is ToolPhase.YIELDED:
                    return None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._cond.wait(min(0.05, remaining))
                else:
                    self._cond.wait(0.05)
        self._notify_transition(call_id, ToolPhase.YIELDED)
        return result

    def discard(self, call_id: str, reason: str = "") -> bool:
        """把未产出的槽位标成墓碑并取消在途任务；已产出或不存在返回 False。"""
        with self._cond:
            slot = self._slots.get(call_id)
            if slot is None or slot.emitted or slot.phase is ToolPhase.TOMBSTONED:
                return False
            if slot.phase is ToolPhase.YIELDED:
                return False
            slot.phase = ToolPhase.TOMBSTONED
            slot.result = None
            slot.reason = reason or "discarded"
            if slot.future is not None:
                slot.future.cancel()
            self._tombstone_log.append(TombstoneCall(
                slot.call.id, slot.call.name, slot.call.ordinal, slot.reason))
            self._cond.notify_all()
        self._notify_transition(call_id, ToolPhase.TOMBSTONED)
        return True

    def discard_unyielded(self, reason: str = "") -> int:
        """流式回退：废弃全部尚未产出的槽位（排队/执行中/已完成未产出）。"""
        with self._lock:
            pending = [call_id for call_id in self._order
                       if not self._slots[call_id].emitted
                       and self._slots[call_id].phase is not ToolPhase.TOMBSTONED]
        count = 0
        for call_id in pending:
            if self.discard(call_id, reason):
                count += 1
        return count

    def tombstones(self) -> tuple[TombstoneCall, ...]:
        with self._lock:
            return tuple(entry for entry in self._tombstone_log)

    def phase_of(self, call_id: str) -> ToolPhase | None:
        with self._lock:
            slot = self._slots.get(call_id)
            return None if slot is None else slot.phase

    def progress_of(self, call_id: str) -> tuple[str, ...]:
        with self._lock:
            slot = self._slots.get(call_id)
            return () if slot is None else tuple(slot.progress)

    def wait_all(self, timeout: float | None = None) -> bool:
        """等待所有槽位离开 queued/executing（不含 yield），返回是否全部完成。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while any(slot.phase in {ToolPhase.QUEUED, ToolPhase.EXECUTING}
                      for slot in self._slots.values()):
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(min(0.05, remaining))
                else:
                    self._cond.wait(0.05)
            return True

    def stats(self) -> dict[str, int]:
        with self._lock:
            counts = {phase.value: 0 for phase in ToolPhase}
            for slot in self._slots.values():
                counts[slot.phase.value] += 1
            return counts

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._cond.notify_all()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _notify_transition(self, call_id: str, phase: ToolPhase) -> None:
        callback = self._on_transition
        if callback is None:
            return
        try:
            callback(call_id, phase)
        except Exception:
            pass


def yieldable_results(items: Sequence[ToolResult | TombstoneCall]) -> list[ToolResult]:
    """过滤掉墓碑，只留可进入模型消息的真实结果。"""
    return [item for item in items if isinstance(item, ToolResult)]


def tombstones_from(items: Sequence[ToolResult | TombstoneCall]) -> list[TombstoneCall]:
    return [item for item in items if isinstance(item, TombstoneCall)]


# ── A11：增量响应装配（边收边验） ───────────────────────────────────────────


@dataclass(frozen=True)
class ToolInputBlock:
    """一个工具调用块的增量视图。"""

    index: int
    call_id: str = ""
    name: str = ""
    arguments_text: str = ""
    ready: bool = False
    error: str = ""


def _json_status(text: str) -> str:
    """区分增量 JSON 的三态：complete / incomplete / invalid。

    截断到一半的 JSON（未闭合字符串或括号）返回 incomplete；已经闭合但语法
    非法的文本返回 invalid，由装配器立即按错误处理而不是永远等待。
    """
    stripped = text.strip()
    if not stripped:
        return "incomplete"
    try:
        json.loads(stripped)
    except json.JSONDecodeError as exc:
        if exc.pos >= len(stripped) or "Unterminated" in exc.msg:
            return "incomplete"
        return "invalid"
    except ValueError:
        return "invalid"
    return "complete"


class IncrementalResponseAssembler:
    """消费模型增量事件，产出规范化 ModelEvent，并在工具参数完整时立即校验。

    - ``feed_text``/``feed_reasoning``：产出 ``text_delta``/``reasoning_delta``。
    - ``start_tool``/``feed_tool_arguments``：产出 ``tool_delta``；参数文本第
      一次成为合法 JSON 对象时按工具规格校验（缺失必填/多余字段/类型），
      通过即产出 ``tool_ready`` 并记入 ``ready_calls``。
    - ``usage``/``finish``：记录用量与结束原因；``summary()`` 返回已装配事实。
    解析失败不抛异常，错误留在块视图，由主循环按协议拒绝。
    """

    def __init__(self, on_event: Callable[[ModelEvent], None] | None = None, *,
                 tool_specs: Mapping[str, ToolSpec] | None = None,
                 max_argument_chars: int = 200_000) -> None:
        if on_event is not None and not callable(on_event):
            raise TypeError("on_event must be callable or None")
        if type(max_argument_chars) is not int or max_argument_chars < 1:
            raise ValueError("max_argument_chars must be a positive integer")
        self._on_event = on_event
        self._tool_specs = dict(tool_specs or {})
        self._max_argument_chars = max_argument_chars
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._blocks: dict[int, dict[str, Any]] = {}
        self._ready: dict[int, ToolCall] = {}
        self._usage: dict[str, Any] = {}
        self._finish_reason = ""
        self._finished = False

    def _emit(self, event: ModelEvent) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:
                pass

    def reset(self) -> None:
        """丢弃流中途失败尝试已装配的增量，供适配器重放前调用。"""
        self._text.clear()
        self._reasoning.clear()
        self._blocks.clear()
        self._ready.clear()
        self._usage.clear()
        self._finish_reason = ""
        self._finished = False

    def feed_text(self, delta: str) -> None:
        if not isinstance(delta, str) or not delta:
            return
        self._text.append(delta)
        self._emit(ModelEvent("text_delta", text=delta))

    def feed_reasoning(self, delta: str) -> None:
        if not isinstance(delta, str) or not delta:
            return
        self._reasoning.append(delta)
        self._emit(ModelEvent("reasoning_delta", text=delta))

    def start_tool(self, index: int, *, call_id: str = "", name: str = "") -> None:
        if type(index) is not int or index < 0:
            raise ProtocolError("tool block index must be a non-negative integer")
        block = self._blocks.get(index)
        if block is None:
            block = {"id": "", "name": "", "arguments": "", "error": "", "ready": False}
            self._blocks[index] = block
        if call_id:
            block["id"] = str(call_id)
        if name:
            block["name"] = str(name)
        self._emit(ModelEvent("tool_delta", payload={
            "index": index, "id": block["id"], "name": block["name"], "phase": "start",
        }))

    def feed_tool_arguments(self, index: int, delta: str) -> ToolCall | None:
        """喂入工具参数增量；该块输入第一次完整且校验通过时返回 ToolCall。"""
        if not isinstance(delta, str) or not delta:
            return None
        block = self._blocks.get(index)
        if block is None:
            block = {"id": "", "name": "", "arguments": "", "error": "", "ready": False}
            self._blocks[index] = block
        if block["ready"] or block["error"]:
            return None
        if len(block["arguments"]) + len(delta) > self._max_argument_chars:
            block["error"] = "tool arguments exceed the streaming limit"
            self._emit(ModelEvent("tool_delta", payload={
                "index": index, "phase": "error", "error": block["error"],
            }))
            return None
        block["arguments"] += delta
        self._emit(ModelEvent("tool_delta", payload={
            "index": index, "id": block["id"], "name": block["name"],
            "phase": "delta", "arguments_delta": delta,
        }))
        return self._try_complete(index, block)

    def _try_complete(self, index: int, block: dict[str, Any]) -> ToolCall | None:
        status = _json_status(block["arguments"])
        if status == "incomplete":
            return None
        if status == "invalid":
            block["error"] = "invalid tool arguments JSON"
            self._emit(ModelEvent("tool_delta", payload={
                "index": index, "phase": "error", "error": block["error"],
            }))
            return None
        try:
            arguments = json.loads(block["arguments"].strip())
        except (json.JSONDecodeError, ValueError) as exc:
            block["error"] = f"invalid tool arguments JSON: {exc}"[:500]
            self._emit(ModelEvent("tool_delta", payload={
                "index": index, "phase": "error", "error": block["error"],
            }))
            return None
        if not isinstance(arguments, Mapping):
            block["error"] = "tool arguments must be a JSON object"
            self._emit(ModelEvent("tool_delta", payload={
                "index": index, "phase": "error", "error": block["error"],
            }))
            return None
        name = str(block["name"] or "").strip()
        spec = self._tool_specs.get(name)
        if spec is not None:
            error = validate_spec_call(spec, dict(arguments))
            if error is not None:
                block["error"] = error[:500]
                self._emit(ModelEvent("tool_delta", payload={
                    "index": index, "phase": "error", "error": block["error"],
                }))
                return None
        call_id = str(block["id"] or "").strip() or f"call_{index}"
        try:
            call = ToolCall(id=call_id, name=name or f"tool_{index}",
                            arguments=dict(arguments), ordinal=index)
        except ProtocolError as exc:
            block["error"] = str(exc)[:500]
            self._emit(ModelEvent("tool_delta", payload={
                "index": index, "phase": "error", "error": block["error"],
            }))
            return None
        block["ready"] = True
        self._ready[index] = call
        self._emit(ModelEvent("tool_ready", payload={
            "index": index, "call_id": call.id, "name": call.name,
            "ordinal": call.ordinal,
        }))
        return call

    def add_usage(self, usage: Mapping[str, Any]) -> None:
        if isinstance(usage, Mapping):
            self._usage.update(dict(usage))
            self._emit(ModelEvent("usage", usage=dict(self._usage)))

    def finish(self, finish_reason: str = "stop") -> ModelEvent:
        self._finish_reason = str(finish_reason or "stop")
        self._finished = True
        event = ModelEvent("block_done", payload={
            "finish_reason": self._finish_reason,
            "text_chars": len("".join(self._text)),
            "tool_blocks": len(self._blocks),
            "ready_calls": len(self._ready),
        })
        self._emit(event)
        return event

    @property
    def text(self) -> str:
        return "".join(self._text)

    @property
    def reasoning(self) -> str:
        return "".join(self._reasoning)

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def finish_reason(self) -> str:
        return self._finish_reason

    @property
    def usage(self) -> dict[str, Any]:
        return dict(self._usage)

    def tool_blocks(self) -> tuple[ToolInputBlock, ...]:
        return tuple(
            ToolInputBlock(index=index, call_id=str(block["id"]),
                           name=str(block["name"]),
                           arguments_text=block["arguments"],
                           ready=bool(block["ready"]), error=str(block["error"]))
            for index, block in sorted(self._blocks.items()))

    @property
    def ready_calls(self) -> tuple[ToolCall, ...]:
        return tuple(self._ready[index] for index in sorted(self._ready))


# ── A1：事件流驱动（可暂停/恢复/取消/逐事件消费） ────────────────────────────


class EventStreamState(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    FINISHED = "finished"
    CLOSED = "closed"


class RunEventStream:
    """把一个同步 ``AgentRuntime.run()`` 暴露为可暂停/恢复/取消的事件流。

    - ``next(timeout)`` 逐事件消费；返回 ``RuntimeEvent`` 或 ``FeedSignal``。
    - 生产端经 ``BoundedEventFeed`` 的信用窗口反压：消费者停拉或显式
      ``pause()`` 后，事件积压到信用窗口上限时运行线程阻塞在投递点，直到
      恢复/取消/关闭；不会静默丢非关键事件（除非硬上限触发 overflow）。
    - ``pause()`` 只挡住消费者取事件，不阻塞已经在途的工具执行；``resume()``
      唤醒；``cancel()`` 置位运行时取消事件并唤醒所有等待；``close()`` 关闭
      投递并尽量停止运行线程。
    - ``result(timeout)`` 等待并返回 ``RunResult``。
    """

    def __init__(self, runtime: Any, *, capacity: int = 100, hard_limit: int = 1000,
                 credit_window: int = 32, include_signals: bool = True) -> None:
        if not hasattr(runtime, "run") or not hasattr(runtime, "add_event_listener"):
            raise TypeError("runtime must provide run() and add_event_listener()")
        self._runtime = runtime
        self._cancel_event = getattr(runtime, "cancel_event", None)
        self._include_signals = bool(include_signals)
        self._feed = BoundedEventFeed(
            capacity=capacity, hard_limit=hard_limit,
            credit_window=credit_window,
            critical=is_critical_stream_event,
            abort_check=self._cancel_event.is_set if self._cancel_event is not None else None)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._state = EventStreamState.CREATED
        self._thread: threading.Thread | None = None
        self._result: RunResult | None = None
        self._error: BaseException | None = None
        self._state_log: list[EventStreamState] = [EventStreamState.CREATED]

    # ── 状态与生命周期 ────────────────────────────────────────────────────

    @property
    def state(self) -> EventStreamState:
        with self._lock:
            return self._state

    @property
    def state_log(self) -> tuple[EventStreamState, ...]:
        with self._lock:
            return tuple(self._state_log)

    @property
    def feed_stats(self) -> FeedStats:
        return self._feed.stats()

    @property
    def result_value(self) -> RunResult | None:
        with self._lock:
            return self._result

    def _set_state_locked(self, state: EventStreamState) -> None:
        self._state = state
        self._state_log.append(state)
        self._cond.notify_all()

    def start(self) -> "RunEventStream":
        with self._cond:
            if self._state is not EventStreamState.CREATED:
                return self
            self._state = EventStreamState.RUNNING
            self._state_log.append(EventStreamState.RUNNING)
            self._thread = threading.Thread(target=self._run, name="agent-event-stream",
                                            daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        try:
            self._runtime.add_event_listener(self._on_event)
            result = self._runtime.run()
        except BaseException as exc:  # 运行线程异常留给 result() 重抛
            with self._cond:
                self._error = exc
            self._feed.close("error")
        else:
            with self._cond:
                self._result = result
            self._feed.close("finished")
        finally:
            with self._cond:
                if self._state in {EventStreamState.RUNNING, EventStreamState.PAUSED}:
                    self._state = EventStreamState.FINISHED
                    self._state_log.append(EventStreamState.FINISHED)
                self._cond.notify_all()
            detach = getattr(self._runtime, "remove_event_listener", None)
            if callable(detach):
                detach(self._on_event)

    def _on_event(self, event: RuntimeEvent) -> None:
        # 运行线程在此调用；block=True 让慢消费者/暂停真正反压生产端。
        self._feed.publish(event, critical=is_critical_stream_event(event), block=True)

    def pause(self) -> bool:
        with self._cond:
            if self._state is not EventStreamState.RUNNING:
                return False
            self._feed._pause_reads(True)
            self._set_state_locked(EventStreamState.PAUSED)
            return True

    def resume(self) -> bool:
        with self._cond:
            if self._state is not EventStreamState.PAUSED:
                return False
            self._feed._pause_reads(False)
            self._set_state_locked(EventStreamState.RUNNING)
            return True

    def cancel(self) -> bool:
        """请求取消运行：置位运行时取消事件并关闭投递通道。"""
        with self._cond:
            if self._state is EventStreamState.CLOSED:
                return False
            if (self._state in {EventStreamState.RUNNING, EventStreamState.PAUSED}
                    and self._result is None and self._error is None
                    and self._cancel_event is not None):
                self._cancel_event.set()
            self._set_state_locked(EventStreamState.CLOSED)
            self._feed.close("cancelled")
            return True

    def close(self) -> None:
        """关闭流：取消运行（若未结束）、关闭投递、短等运行线程收尾。"""
        self.cancel()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)

    def result(self, timeout: float | None = None) -> RunResult:
        with self._cond:
            deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
            while self._result is None and self._error is None:
                if self._thread is None:
                    raise RuntimeError("stream has not been started")
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("run stream result not ready")
                    self._cond.wait(min(0.05, remaining))
                else:
                    self._cond.wait(0.05)
            if self._error is not None:
                raise self._error
            assert self._result is not None
            return self._result

    # ── 消费端 ────────────────────────────────────────────────────────────

    def next(self, timeout: float | None = None,
             ) -> RuntimeEvent | FeedSignal | None:
        """取下一个事件；流关闭且耗尽返回 None。暂停期间阻塞等待恢复。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        self.start()
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            item = self._feed.take(timeout=remaining)
            if self._include_signals or not isinstance(item, FeedSignal):
                return item

    def __iter__(self) -> Iterator[RuntimeEvent | FeedSignal]:
        return self

    def __next__(self) -> RuntimeEvent | FeedSignal:
        item = self.next(timeout=None)
        if item is None:
            raise StopIteration
        return item


__all__ = [
    "BoundedEventFeed",
    "EventStreamState",
    "FeedSignal",
    "FeedStats",
    "IncrementalResponseAssembler",
    "RunEventStream",
    "StreamingProgress",
    "StreamingToolExecutor",
    "TombstoneCall",
    "ToolInputBlock",
    "ToolPhase",
    "is_critical_stream_event",
    "tombstones_from",
    "yieldable_results",
]