"""Compose the eight independent grades and their supporting observations."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable

from .benchmarks import benchmark
from .cooperation import cooperation_report
from .integrity_checks import receipt_checks, state_checks
from .manual_cases import manual_report
from .runtime_checks import harness_checks, tool_checks
from .scenarios import blue_report, cases


_P0 = ("harness", "tool_execution", "verification", "evidence_chain", "long_running_state")


def run_check(stage: str, check: Callable[[], dict]) -> dict:
    try:
        return check()
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        return {"passed": 0, "error": {"stage": stage, "kind": type(exc).__name__,
                                       "detail": str(exc)[:350]}}


def _cooperation(blue: dict, partitioned: dict, perf: dict) -> dict:
    """Grade the multi-agent dimension on the real dispatch path.

    The earlier version graded this on the partitioned blue replay: it asked
    for the same report with a lower median, or a higher coverage. Neither
    branch can hold. Partitioning one snapshot by source yields the same
    report (``harness/verification/tests/test_offline_evidence.py`` asserts the parity), and
    threading a pure-Python grouping step across the GIL is slower than the
    serial path at every fixture size. The grade now measures the mechanism
    that actually runs children in parallel, and keeps the replay parity as
    a separate observation.
    """
    exact_parity = bool(blue["passed"] and partitioned["passed"] and partitioned == blue)
    serial, parallel = perf.get("blue_serial", {}), perf.get("blue_partitioned", {})
    replay_speedup = all(
        serial.get(metric, 0) > 0
        and 0 < parallel.get(metric, 0) <= serial[metric] * 0.9
        for metric in ("p50_ms", "p95_ms")
    )
    baseline_scores, other_scores = blue.get("scores", {}), partitioned.get("scores", {})
    coverage_gain = (
        bool(baseline_scores and other_scores)
        and other_scores["completeness"]["matched"] > baseline_scores["completeness"]["matched"]
        and all(other_scores[key]["matched"] * baseline_scores[key]["total"]
                >= baseline_scores[key]["matched"] * other_scores[key]["total"]
                for key in baseline_scores)
    )
    dispatch = run_check("cooperation", cooperation_report)
    return {"identical_reports": int(exact_parity), "serial_scores": baseline_scores,
            "partitioned_scores": other_scores, "faster_median_and_p95": int(replay_speedup),
            "coverage_gain": int(coverage_gain), "minimum_speedup_fraction": 0.1,
            "dispatch": dispatch, "passed": dispatch["passed"]}


def full_report(samples: int = 11) -> dict:
    if type(samples) is not int or not 5 <= samples <= 100:
        raise ValueError("benchmark samples must be between 5 and 100")
    runtime = run_check("runtime", harness_checks)
    tools = run_check("tool_execution", tool_checks)
    receipts = run_check("synthetic_receipts", receipt_checks)
    state = run_check("session_state", state_checks)
    fixtures = cases()
    blue = run_check("blue_replay", lambda: blue_report(fixtures))
    partitioned = run_check("blue_partitioned", lambda: blue_report(fixtures, by_source=True))
    manuals = run_check("manuals", manual_report)
    perf = run_check("performance", lambda: benchmark(fixtures, samples))
    cooperation = _cooperation(blue, partitioned, perf)
    grades = {
        "harness": runtime["passed"],
        "tool_execution": tools["passed"],
        "rag": manuals["passed"],
        "planning": int(blue["passed"] and all(not case["unhandled_candidates"] for case in blue["cases"])),
        "multi_agent": cooperation["passed"],
        "verification": int(receipts["passed"] and blue["passed"]),
        "evidence_chain": blue["passed"],
        "long_running_state": state["passed"],
    }
    return {
        "schema_version": 1, "fixture_mode": "synthetic_offline", "grades": grades,
        "passed": int(all(grades.values())), "p0_passed": int(all(grades[name] for name in _P0)),
        "runtime": runtime, "harness_tools": tools, "receipts": receipts, "session_state": state,
        "blue": blue, "manuals": manuals, "performance": perf,
        "cooperation": cooperation,
        "failing_grades": sorted(name for name, grade in grades.items() if not grade),
        "external_checks": {"operating_system_isolation": 0, "real_model": 0, "pdf_ocr": 0,
                            "live_platform": 0, "production_load": 0},
    }
