"""Measure the real multi-agent dispatch path.

The offline acceptance report grades a "multi_agent" dimension. Grading it on
a synthetic proxy cannot work: partitioning one snapshot by source produces
exactly the same report, so neither branch of the grade (identical report with
a lower median, or a higher coverage) can ever hold. This module measures the
mechanism that actually runs children in parallel, so the grade reports a
measured fact about the harness rather than a property of a fixture.
"""
from __future__ import annotations

import statistics
import time
from typing import Any

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.contracts import RunResult, RunStatus
from agent_runtime.tasks import ChildRuntime, SubagentDispatcher, SubagentRequest

# Each child waits this long, so a serial run costs children * CHILD_DELAY and
# a parallel run costs roughly one delay. The delay must dominate thread start
# cost, otherwise the measurement only exposes the scheduler.
CHILD_DELAY_SECONDS = 0.05
CHILD_COUNT = 4
SAMPLES = 5


def _child_runtime(child_id: str) -> ChildRuntime:
    """A child that sleeps once and then reports success."""

    class _Child:
        def run(self) -> RunResult:
            time.sleep(CHILD_DELAY_SECONDS)
            return RunResult(
                RunStatus.COMPLETED,
                [{"role": "assistant", "content": f"child {child_id} done"}],
                1, (), (), run_id=f"run-{child_id}")

    return ChildRuntime(runtime=_Child(), session_id=f"session-{child_id}")


def _dispatcher() -> SubagentDispatcher:
    return SubagentDispatcher(
        RequestAttemptBudget(None, None),
        build_child=lambda _budget, child_id, _request: _child_runtime(child_id))


def _run_serial() -> None:
    dispatcher = _dispatcher()
    for index in range(CHILD_COUNT):
        dispatcher.dispatch(SubagentRequest(task="work", label=f"child-{index}"))


def _run_parallel() -> None:
    dispatcher = _dispatcher()
    futures = dispatcher.dispatch_many([
        SubagentRequest(task="work", label=f"child-{index}")
        for index in range(CHILD_COUNT)])
    for future in futures:
        future.result(timeout=60)


def _measure(operation, samples: int) -> dict[str, float]:
    operation()
    elapsed = []
    for _ in range(samples):
        started = time.perf_counter()
        operation()
        elapsed.append((time.perf_counter() - started) * 1000)
    ordered = sorted(elapsed)
    return {
        "p50_ms": statistics.median(elapsed),
        "p95_ms": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))],
    }


def cooperation_report(samples: int = SAMPLES) -> dict[str, Any]:
    """Measure serial and parallel child dispatch and report the speedup."""
    serial = _measure(_run_serial, samples)
    parallel = _measure(_run_parallel, samples)
    speedup = (serial["p50_ms"] / parallel["p50_ms"]
               if parallel["p50_ms"] > 0 else 0.0)
    return {
        "children": CHILD_COUNT,
        "child_delay_ms": CHILD_DELAY_SECONDS * 1000,
        "serial": serial,
        "parallel": parallel,
        "speedup": speedup,
        "passed": int(speedup > 1.0),
    }
