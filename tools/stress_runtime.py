#!/usr/bin/env python3
"""Repeat the runtime-critical tests and record one JSON report per run.

This is a harness stress check, not a model benchmark. It exercises the paths
that stop runs: the shared engine, CTF reconciliation, local chat, the CTF run
adapter and the production receipts. It never talks to the competition.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODULES = (
    "test_agent_runtime_engine",
    "test_ctf_reconciliation",
    "test_ctf_run_adapter",
    "test_local_chat",
    "test_production",
)


def _environment():
    import os
    env = dict(os.environ)
    tests = str(ROOT / "harness" / "verification" / "tests")
    env["PYTHONPATH"] = os.pathsep.join([tests, str(ROOT / "harness" / "src"), str(ROOT), env.get("PYTHONPATH", "")])
    return env


def run_round(modules, timeout):
    command = [sys.executable, "-m", "unittest", "-v", *modules]
    started = time.monotonic()
    completed = subprocess.run(
        command, cwd=ROOT, env=_environment(), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)
    elapsed = round(time.monotonic() - started, 2)
    output = (completed.stdout or "") + (completed.stderr or "")
    failures = [line.strip() for line in output.splitlines()
                if line.startswith(("FAIL:", "ERROR:"))]
    return {
        "ok": completed.returncode == 0 and not failures,
        "returncode": completed.returncode,
        "elapsed_s": elapsed,
        "failures": failures,
        "tail": "\n".join(output.splitlines()[-12:]),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--full", action="store_true",
                        help="run the whole test suite instead of the runtime set")
    parser.add_argument("--report-dir", default=str(ROOT / "logs" / "stress"))
    args = parser.parse_args()
    if args.rounds < 1:
        print("rounds must be positive", file=sys.stderr)
        return 2

    modules = DEFAULT_MODULES
    full_command = [sys.executable, "-m", "unittest", "discover", "-s", "harness/verification/tests", "-v"]

    started = time.monotonic()
    rounds = []
    for index in range(args.rounds):
        result = (_run_full(full_command, args.timeout) if args.full
                  else run_round(modules, args.timeout))
        result["round"] = index + 1
        rounds.append(result)
        print(f"[stress] round {index + 1}/{args.rounds} ok={result['ok']} "
              f"{result['elapsed_s']}s", flush=True)
        if not result["ok"]:
            print(result["tail"], file=sys.stderr, flush=True)
            break

    report = {
        "started_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "full" if args.full else "runtime",
        "rounds": rounds,
        "ok": all(item["ok"] for item in rounds) and len(rounds) == args.rounds,
        "elapsed_s": round(time.monotonic() - started, 2),
    }
    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = report_dir / f"stress-{stamp}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    latest = report_dir / "latest.json"
    latest.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                      encoding="utf-8")
    print(f"[stress] report {path}", flush=True)
    return 0 if report["ok"] else 1


def _run_full(command, timeout):
    started = time.monotonic()
    completed = subprocess.run(
        command, cwd=ROOT, env=_environment(), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)
    output = (completed.stdout or "") + (completed.stderr or "")
    failures = [line.strip() for line in output.splitlines()
                if line.startswith(("FAIL:", "ERROR:"))]
    return {
        "ok": completed.returncode == 0 and not failures,
        "returncode": completed.returncode,
        "elapsed_s": round(time.monotonic() - started, 2),
        "failures": failures,
        "tail": "\n".join(output.splitlines()[-12:]),
    }


if __name__ == "__main__":
    raise SystemExit(main())
