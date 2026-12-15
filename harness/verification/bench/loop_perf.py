"""Deterministic micro-benchmark for Slice 5A loop & context hot paths.

Run:
    python harness/verification/bench/loop_perf.py
    python harness/verification/bench/loop_perf.py --json
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SOURCE_ROOT = REPO_ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from agent_runtime.domains.ctf_tools import shell as ctf_shell  # noqa: E402
from oi_core.context._core import (  # noqa: E402
    _cached_flat_message_utf8_bytes,
    _cached_text_utf8_bytes,
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
    payload_utf8_bytes,
)
from oi_core.engine.loop import _clone_message  # noqa: E402


def _build_conversation(num_turns: int = 100) -> list[dict[str, Any]]:
    """Build a deterministic 200-message (100-turn) conversation."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a deterministic solver."},
        {"role": "user", "content": "Inspect workspace and solve target."},
    ]
    for turn in range(num_turns - 1):
        if turn % 3 == 0:
            messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": f"call-{turn}",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": f'{{"path":"src/mod_{turn}.py"}}',
                    },
                }],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": f"call-{turn}",
                "name": "read_file",
                "content": f"chunk-{turn} 中文校验 " + ("x" * 380),
            })
        else:
            messages.append({
                "role": "assistant",
                "content": f"Step {turn}: verified intermediate state.",
            })
            messages.append({
                "role": "user",
                "content": f"Continue step {turn} (检查上下文性能).",
            })
    return messages


def _baseline_payload_utf8_bytes(messages: list[dict[str, Any]]) -> int:
    encoded = json.dumps(
        messages, ensure_ascii=False, separators=(",", ":"), default=str
    ).encode("utf-8")
    return len(encoded) + 16


def bench_estimation(num_turns: int = 100) -> dict[str, Any]:
    """Benchmark 100-turn / 200-message estimation: stdlib json.dumps vs orjson + cache."""
    full_history = _build_conversation(num_turns)
    # 3 estimations per turn (threshold, window grade, budget reservation) as history grows.
    turn_slices = [full_history[: 2 + 2 * t] for t in range(num_turns)]

    t0 = time.perf_counter()
    baseline_totals: list[int] = []
    for msgs in turn_slices:
        for _ in range(3):
            baseline_totals.append(_baseline_payload_utf8_bytes(msgs))
    baseline_ms = (time.perf_counter() - t0) * 1000.0

    _cached_flat_message_utf8_bytes.cache_clear()
    _cached_text_utf8_bytes.cache_clear()
    t1 = time.perf_counter()
    optimized_totals: list[int] = []
    for msgs in turn_slices:
        for _ in range(3):
            optimized_totals.append(payload_utf8_bytes(msgs))
    optimized_ms = (time.perf_counter() - t1) * 1000.0

    if baseline_totals != optimized_totals:
        raise AssertionError("Optimized estimation diverged from stdlib baseline")

    calls = num_turns * 3
    return {
        "turns": num_turns,
        "max_messages": len(full_history),
        "estimation_calls": calls,
        "baseline_ms": round(baseline_ms, 3),
        "optimized_ms": round(optimized_ms, 3),
        "speedup_x": round(baseline_ms / max(optimized_ms, 1e-6), 2),
        "optimized_calls_per_sec": round(calls / max(optimized_ms / 1000.0, 1e-9), 1),
    }


def bench_context_prep(num_turns: int = 100) -> dict[str, Any]:
    """Benchmark 100-turn CoW cloning & context prep vs full deepcopy baseline."""
    full_history = _build_conversation(num_turns)
    turn_slices = [full_history[: 2 + 2 * t] for t in range(num_turns)]

    def always_fits(_cand: Any, _min_out: int) -> bool:
        return True

    def below_threshold(_cand: Any) -> int:
        return 1000

    t0 = time.perf_counter()
    for msgs in turn_slices:
        # Baseline: 4 deepcopies per turn (loop + micro + auto + to_fit).
        _ = deepcopy(msgs)
        _ = deepcopy(msgs)
        _ = deepcopy(msgs)
        _ = deepcopy(msgs)
    baseline_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    for msgs in turn_slices:
        req = [_clone_message(m) for m in msgs]
        req, _, _ = micro_compact_messages(req, keep_recent=4)
        req, _, _ = maybe_auto_compact_messages(
            req, estimate_input_tokens=below_threshold, context_window_tokens=100_000,
        )
        req, _, _ = compact_messages_to_fit(req, always_fits)
    optimized_ms = (time.perf_counter() - t1) * 1000.0

    return {
        "turns": num_turns,
        "max_messages": len(full_history),
        "baseline_deepcopy_ms": round(baseline_ms, 3),
        "optimized_cow_ms": round(optimized_ms, 3),
        "speedup_x": round(baseline_ms / max(optimized_ms, 1e-6), 2),
    }


def bench_run_bash_responsiveness(runs: int = 10) -> dict[str, Any]:
    """Benchmark fast-exit responsiveness of shell.run_bash with cancel_event."""
    samples_ms: list[float] = []
    cancel_event = threading.Event()
    with tempfile.TemporaryDirectory() as tmp:
        for _ in range(runs):
            t0 = time.perf_counter()
            out = ctf_shell.run_bash(
                "echo ok", timeout=10, cancel_event=cancel_event, work_dir=tmp,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if "ok" not in out:
                raise AssertionError(f"Unexpected run_bash output: {out!r}")
            samples_ms.append(elapsed_ms)
    ordered = sorted(samples_ms)
    p95_idx = min(len(ordered) - 1, max(0, int(0.95 * (len(ordered) - 1))))
    return {
        "runs": runs,
        "avg_ms": round(statistics.mean(samples_ms), 3),
        "median_ms": round(statistics.median(samples_ms), 3),
        "p95_ms": round(ordered[p95_idx], 3),
        "max_ms": round(max(samples_ms), 3),
    }


def run_benchmark() -> dict[str, Any]:
    return {
        "estimation": bench_estimation(100),
        "context_prep": bench_context_prep(100),
        "run_bash_fast_exit": bench_run_bash_responsiveness(10),
    }


def _print_table(summary: dict[str, Any]) -> None:
    est = summary["estimation"]
    ctx = summary["context_prep"]
    sh = summary["run_bash_fast_exit"]
    print("=== Slice 5A Loop Performance Benchmark ===")
    print(
        f"{'Workload':<30} {'Baseline (ms)':>14} {'Optimized (ms)':>15} {'Speedup':>10}"
    )
    print("-" * 73)
    print(
        f"{'100-turn estimation (300x)':<30} {est['baseline_ms']:>14.3f} "
        f"{est['optimized_ms']:>15.3f} {est['speedup_x']:>9.2f}x"
    )
    print(
        f"{'100-turn CoW & context prep':<30} {ctx['baseline_deepcopy_ms']:>14.3f} "
        f"{ctx['optimized_cow_ms']:>15.3f} {ctx['speedup_x']:>9.2f}x"
    )
    print(
        f"{'run_bash fast exit (avg/p95)':<30} {'n/a':>14} "
        f"{sh['avg_ms']:>7.2f}/{sh['p95_ms']:<7.2f} {'event':>10}"
    )
    print()
    print(json.dumps(summary, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Slice 5A loop performance benchmark")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary only")
    args = parser.parse_args(argv)
    summary = run_benchmark()
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        _print_table(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
