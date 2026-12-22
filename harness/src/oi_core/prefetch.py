"""并行启动预取（A13）。

启动阶段常要准备互不依赖的资源：MCP 工具清单、技能索引、工作区元数据。
串行准备让首个工具白等所有清单；这里用线程池同时开跑，单项失败只记在
自己的结果里，不拖垮其余项，也不阻断主循环。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class PrefetchItem:
    """单项预取结果；失败项带 error，ok 为 False，value 为 None。"""

    name: str
    ok: bool
    value: Any = None
    error: str = ""
    elapsed_ms: float = 0.0

    def to_event(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok,
                "elapsed_ms": round(self.elapsed_ms, 3), "error": self.error}


@dataclass(frozen=True)
class PrefetchBatch:
    """一次并行预取的汇总，items 顺序与输入任务顺序一致。"""

    items: tuple[PrefetchItem, ...]
    wall_ms: float
    serial_ms: float

    def value(self, name: str, default: Any = None) -> Any:
        for item in self.items:
            if item.name == name:
                return item.value if item.ok else default
        return default

    @property
    def ok_names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.items if item.ok)

    @property
    def failed(self) -> dict[str, str]:
        return {item.name: item.error for item in self.items if not item.ok}

    @property
    def values(self) -> dict[str, Any]:
        return {item.name: item.value for item in self.items if item.ok}

    def to_event(self) -> dict[str, Any]:
        return {"wall_ms": round(self.wall_ms, 3),
                "serial_ms": round(self.serial_ms, 3),
                "tasks": [item.to_event() for item in self.items]}


class ParallelPrefetcher:
    """把一组无依赖的预取任务一次性提交线程池并发执行。"""

    def __init__(self, tasks: Mapping[str, Callable[[], Any]],
                 *, max_workers: int | None = None) -> None:
        if not isinstance(tasks, Mapping):
            raise TypeError("tasks must be a mapping of name -> callable")
        cleaned: list[tuple[str, Callable[[], Any]]] = []
        for name, fn in tasks.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("prefetch task name must be a non-empty string")
            if not callable(fn):
                raise TypeError(f"prefetch task {name!r} must be callable")
            cleaned.append((name, fn))
        if max_workers is not None and int(max_workers) < 1:
            raise ValueError("max_workers must be positive")
        self._tasks = tuple(cleaned)
        self._max_workers = max_workers

    def run(self) -> PrefetchBatch:
        if not self._tasks:
            return PrefetchBatch((), 0.0, 0.0)
        workers = self._max_workers or len(self._tasks)
        started = time.perf_counter()
        slots: dict[str, PrefetchItem] = {}
        lock = threading.Lock()

        def execute(name: str, fn: Callable[[], Any]) -> None:
            t0 = time.perf_counter()
            try:
                value = fn()
                item = PrefetchItem(name, True, value, "", (time.perf_counter() - t0) * 1000.0)
            except Exception as exc:  # noqa: BLE001 - 单项失败不能拖垮启动
                item = PrefetchItem(name, False, None,
                                    f"{type(exc).__name__}: {exc}"[:500],
                                    (time.perf_counter() - t0) * 1000.0)
            with lock:
                slots[name] = item

        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="oi-prefetch") as pool:
            futures = [pool.submit(execute, name, fn) for name, fn in self._tasks]
            for future in futures:
                future.result()
        wall = (time.perf_counter() - started) * 1000.0
        items = tuple(slots[name] for name, _ in self._tasks)
        serial = sum(item.elapsed_ms for item in items)
        return PrefetchBatch(items, wall, serial)