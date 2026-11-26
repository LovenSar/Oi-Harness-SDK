#!/usr/bin/env python3
"""Summarize champion_agent run artifacts for the fixed regression set.

The platform grades answers; this tool grades the runtime.  It reads the
candidate result, task metadata and optional run log, then reports solve
outcome, tool/model calls, elapsed time and a failure class.  Platform errors
are counted separately so a restarted or unfunded run does not look like a
solver failure.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

TOOL_LINE = re.compile(r"^\s*\[\d+\]\s+([a-z_]+):", re.MULTILINE)
PLATFORM_MARKERS = (
    "server restarted", "restart_requeued", "range_not_ready",
    "platform_error", "platform error", "platform unavailable",
)
LOG_NAMES = ("run.log", "stdout.log", "agent.log", "champion.log")


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def read_log(run_dir: Path, explicit: Path | None = None) -> str:
    if explicit is not None:
        try:
            return explicit.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
    parts = []
    for name in LOG_NAMES:
        path = run_dir / name
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    return "\n".join(parts)


def as_int(value: Any, default: int | None = 0) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return default


def as_float(value: Any) -> float | None:
    if type(value) in (int, float) and value >= 0:
        return float(value)
    return None


def classify(result: dict, log: str) -> str:
    if not result:
        return "no_result"
    if result.get("stop_reason") == "dry_run":
        return "dry_run"
    if result.get("stop_reason") == "no_task":
        return "no_task"
    if result.get("fully_solved") is True:
        return "solved"
    solved = result.get("solved")
    if isinstance(solved, list) and solved:
        return "partial"
    lower = log.lower()
    if "no_model" in lower or "no_llm_key" in lower:
        return "no_model"
    if any(m in lower for m in PLATFORM_MARKERS):
        return "platform_error"
    if result.get("stop_reason") == "llm_error" or "llm error" in lower:
        return "llm_error"
    if log.count("unparsed model reply") >= 4:
        return "parse_error"
    if ("attempts_remaining=0" in log or "3 rejected attempts" in log
            or "has no attempts remaining" in log):
        return "attempts_exhausted"
    if result.get("stop_reason") == "max_turns":
        return "max_turns"
    return "unsolved"


def metrics_for_run(run_dir: Path, log_path: Path | None = None,
                    regression: dict[str, dict] | None = None) -> dict:
    result = read_json(run_dir / "result.json")
    task = read_json(run_dir / "task.json")
    runtime_state = read_json(run_dir / "runtime_state.json")
    challenge = task.get("challenge") if isinstance(task.get("challenge"), dict) else {}
    questions = task.get("questions") if isinstance(task.get("questions"), list) else []
    question_ids = [str(item.get("id")) for item in questions
                    if isinstance(item, dict) and item.get("id")]
    solved = result.get("solved") if isinstance(result.get("solved"), list) else []
    solved_ids = [str(item) for item in solved]
    answers = result.get("answers") if isinstance(result.get("answers"), dict) else {}
    log = read_log(run_dir, log_path)

    tool_calls = as_int(result.get("tool_calls_made"), None)
    if tool_calls is None:
        tool_calls = len(TOOL_LINE.findall(log))
    model_calls = as_int(result.get("model_calls"), None)
    turns = as_int(result.get("turns"), None)
    input_tokens = as_int(result.get("input_tokens"), None)
    output_tokens = as_int(result.get("output_tokens"), None)
    elapsed = as_float(result.get("elapsed_seconds"))
    challenge_id = str(challenge.get("id") or result.get("challenge_id") or "")
    expected = (regression or {}).get(challenge_id, {})
    difficulty = str(challenge.get("difficulty") or expected.get("difficulty") or "unknown")
    solved_count = len(set(solved_ids) & set(question_ids)) if question_ids else len(set(solved_ids))
    question_count = len(question_ids)
    plan = runtime_state.get("plan") if isinstance(runtime_state.get("plan"), list) else []
    plan_steps = len(plan)
    plan_done = sum(1 for step in plan if isinstance(step, dict)
                    and step.get("status") == "done")
    artifact_dir = run_dir / "artifacts"
    artifacts = sum(1 for path in artifact_dir.glob("*") if path.is_file()) \
        if artifact_dir.is_dir() else 0

    row = {
        "run": run_dir.name,
        "path": str(run_dir),
        "challenge_id": challenge_id,
        "challenge": str(challenge.get("name") or ""),
        "category": str(challenge.get("category") or ""),
        "difficulty": difficulty,
        "prior": str(expected.get("prior") or ""),
        "questions": question_count,
        "solved_questions": solved_count,
        "answered_questions": len(answers),
        "fully_solved": result.get("fully_solved") is True,
        "stop_reason": str(result.get("stop_reason") or ""),
        "tool_calls": tool_calls,
        "model_calls": model_calls,
        "turns": turns,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "elapsed_seconds": elapsed,
        "runtime": str(result.get("runtime") or runtime_state.get("runtime") or "v1"),
        "plan_steps": plan_steps,
        "plan_done": plan_done,
        "replans": as_int(runtime_state.get("replan_count"), 0),
        "artifacts": artifacts,
        "llm_errors": log.count("LLM error"),
        "parse_failures": log.count("unparsed model reply"),
        "has_log": bool(log),
        "outcome": classify(result, log),
    }
    return row


def load_regression(path: Path | None) -> dict[str, dict]:
    if path is None:
        return {}
    data = read_json(path)
    tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
    return {str(item["id"]): item for item in tasks
            if isinstance(item, dict) and item.get("id")}


def discover_runs(run_dirs: list[Path], runs_root: Path | None) -> list[Path]:
    found: list[Path] = []
    for path in run_dirs:
        if path not in found:
            found.append(path)
    if runs_root is not None:
        for result in sorted(runs_root.rglob("result.json")):
            parent = result.parent
            if parent not in found:
                found.append(parent)
    return found


def summarize(rows: list[dict], regression: dict[str, dict]) -> dict:
    outcomes = Counter(row["outcome"] for row in rows)
    by_difficulty: dict[str, Counter] = {}
    by_runtime: dict[str, Counter] = {}
    for row in rows:
        by_difficulty.setdefault(row["difficulty"], Counter())[row["outcome"]] += 1
        by_runtime.setdefault(row["runtime"], Counter())[row["outcome"]] += 1
    question_total = sum(row["questions"] for row in rows)
    question_solved = sum(row["solved_questions"] for row in rows)

    def average(key: str) -> float | None:
        values = [row[key] for row in rows if row[key] is not None]
        return round(sum(values) / len(values), 3) if values else None

    def total(key: str) -> int | None:
        values = [row[key] for row in rows if row[key] is not None]
        return sum(values) if values else None

    summary = {
        "runs": len(rows),
        "outcomes": dict(sorted(outcomes.items())),
        "fully_solved": outcomes.get("solved", 0),
        "partial": outcomes.get("partial", 0),
        "question_total": question_total,
        "question_solved": question_solved,
        "question_solve_rate": round(question_solved / question_total, 4) if question_total else None,
        "tool_calls_total": total("tool_calls"),
        "tool_calls_avg": average("tool_calls"),
        "model_calls_total": total("model_calls"),
        "model_calls_avg": average("model_calls"),
        "input_tokens_total": total("input_tokens"),
        "output_tokens_total": total("output_tokens"),
        "elapsed_seconds_total": round(sum(row["elapsed_seconds"] for row in rows
                                          if row["elapsed_seconds"] is not None), 3)
        if any(row["elapsed_seconds"] is not None for row in rows) else None,
        "elapsed_seconds_avg": average("elapsed_seconds"),
        "llm_errors": sum(row["llm_errors"] for row in rows),
        "parse_failures": sum(row["parse_failures"] for row in rows),
        "replans_total": sum(row["replans"] for row in rows),
        "artifacts_total": sum(row["artifacts"] for row in rows),
        "by_difficulty": {key: dict(sorted(value.items()))
                          for key, value in sorted(by_difficulty.items())},
        "by_runtime": {key: dict(sorted(value.items()))
                       for key, value in sorted(by_runtime.items())},
    }
    if regression:
        observed = {row["challenge_id"] for row in rows if row["challenge_id"]}
        expected = set(regression)
        summary["regression_coverage"] = {
            "expected": len(expected),
            "observed": len(expected & observed),
            "missing": sorted(expected - observed),
            "unexpected": sorted(observed - expected),
        }
    return summary


def print_table(rows: list[dict]) -> None:
    print(f"{'RUN':24} {'CHALLENGE':15} {'OUTCOME':17} {'SOLVED':>7} "
          f"{'TOOLS':>6} {'MODEL':>6} {'TIME':>8} {'STOP':>14}")
    for row in rows:
        solved = f"{row['solved_questions']}/{row['questions']}"
        tools = "" if row["tool_calls"] is None else str(row["tool_calls"])
        model = "" if row["model_calls"] is None else str(row["model_calls"])
        elapsed = "" if row["elapsed_seconds"] is None else f"{row['elapsed_seconds']:.1f}s"
        print(f"{row['run'][:24]:24} {row['challenge_id'][:15]:15} "
              f"{row['outcome']:17} {solved:>7} {tools:>6} {model:>6} "
              f"{elapsed:>8} {row['stop_reason'][:14]:>14}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, action="append", default=[])
    parser.add_argument("--runs-root", type=Path)
    parser.add_argument("--log", type=Path,
                        help="log file for a single run; otherwise run.log/stdout.log are used")
    parser.add_argument("--regression-set", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    run_dirs = discover_runs(args.run_dir, args.runs_root)
    if not run_dirs:
        parser.error("provide --run-dir or --runs-root with at least one run")
    if args.log and len(run_dirs) != 1:
        parser.error("--log is only valid with exactly one run")
    regression = load_regression(args.regression_set)
    rows = [metrics_for_run(run_dir, args.log if args.log and len(run_dirs) == 1 else None,
                            regression)
            for run_dir in run_dirs]
    summary = summarize(rows, regression)
    if args.json:
        print(json.dumps({"runs": rows, "summary": summary}, ensure_ascii=False, indent=2))
    else:
        print_table(rows)
        print()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
