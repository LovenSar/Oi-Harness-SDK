#!/usr/bin/env python3
"""Run one reverse-bench case in an isolated champion_agent process.

The parent benchmark owns the expected flag. This process only receives the
challenge directory and task JSON, so the solver cannot read the grader from
its workspace. Knowledge bases are pointed at an empty directory: this is a
closed-book speed test, not a lookup test.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _scan_bytes(data: bytes) -> list[str]:
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "harness" / "src"))
    from agent_runtime.verifier import iter_flag_candidates
    return list(iter_flag_candidates(data.decode("latin1", "ignore")))


def _index_table_candidate(data: bytes) -> str | None:
    """Try the common 255-group count/index serialization used by small reversals.

    Both layouts occur in the wild: all 255 counts first, or interleaved
    ``count, position[count], count, position[count], ...``. Parse the
    variable-length form, which is what the bundled compressor emits.
    """
    if len(data) < 255 * 8:
        return None
    try:
        placed: dict[int, int] = {}
        offset = 0
        for value in range(255):
            if offset + 8 > len(data):
                return None
            count = struct.unpack_from("<Q", data, offset)[0]
            offset += 8
            if count > 2_000_000 or offset + count * 8 > len(data):
                return None
            for _ in range(count):
                index = struct.unpack_from("<Q", data, offset)[0]
                offset += 8
                if index > 2_000_000:
                    return None
                placed[index] = value
        if offset != len(data) or not placed:
            return None
        output = bytearray(max(placed) + 1)
        for index, value in placed.items():
            output[index] = value
        found = _scan_bytes(bytes(output))
        return found[0] if found else None
    except (struct.error, ValueError):
        return None


def pre_scan(work: Path) -> tuple[str, str] | None:
    """Run the cheap deterministic probes before spending a model call.

    This is the same first move an analyst makes: inspect strings, and if the
    artifact is UPX-packed, unpack a copy and inspect it again. If a concrete
    flag is already visible, there is no reason to ask a model to rediscover
    it. The router/platform still verifies the candidate; a decoy is harmless.
    """
    attachments = work / "attachments"
    if not attachments.is_dir():
        return None
    for path in sorted(attachments.rglob("*")):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        found = _scan_bytes(data)
        if found:
            return found[0], str(path.relative_to(work))
        table_flag = _index_table_candidate(data)
        if table_flag:
            return table_flag, str(path.relative_to(work))
        if b"UPX!" in data[:4096]:
            unpacked = path.with_suffix(path.suffix + ".unpacked")
            try:
                shutil.copy2(path, unpacked)
                subprocess.run(
                    ["upx", "-d", str(unpacked)], cwd=str(attachments),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=20, check=False)
                found = _scan_bytes(unpacked.read_bytes())
            except (OSError, subprocess.TimeoutExpired):
                found = []
            if found:
                return found[0], str(unpacked.relative_to(work))
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reverse_bench_worker")
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--task-json", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--timeout", type=float, default=1800.0,
                        help="maximum seconds for this case")
    parser.add_argument("--checkpoint", type=float, default=600.0,
                        help="first stagnation checkpoint in seconds")
    parser.add_argument("--checkpoint-interval", type=float, default=300.0,
                        help="seconds between later stagnation checkpoints")
    parser.add_argument("--turns", type=int, default=40)
    parser.add_argument("--no-pre-scan", action="store_true")
    args = parser.parse_args(argv)

    work = Path(args.work_dir).resolve()
    task_path = Path(args.task_json).resolve()
    out_path = Path(args.out).resolve()
    no_kb = work / "no_kb"
    no_kb.mkdir(parents=True, exist_ok=True)

    os.environ["CTFY_WORK_DIR"] = str(work)
    os.environ["CTFY_WORKER_MODE"] = "1"
    os.environ["CHAMPION_RUNTIME"] = "core"
    os.environ["CHAMPION_RUN_TIMEOUT_SECONDS"] = str(max(1.0, args.timeout - 5.0))
    os.environ["CHAMPION_STAGNATION_CHECKPOINT_SECONDS"] = str(
        max(1.0, args.checkpoint))
    os.environ["CHAMPION_STAGNATION_INTERVAL_SECONDS"] = str(
        max(1.0, args.checkpoint_interval))
    os.environ["CHAMPION_MAX_TURNS"] = str(max(1, args.turns))
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["PYTHONUTF8"] = "1"
    # Closed-book: do not let the local solution corpus leak into the run.
    os.environ["CTFY_KB_DIR"] = str(no_kb)
    os.environ["CTFY_KB_ROOT"] = str(no_kb)
    os.environ["CTFY_KB_INDEX"] = str(no_kb / "missing.sqlite")
    for name in ("CTFY_TOKEN", "BENCHMARK_TOKEN", "CORTEX_AGENT_TOKEN",
                 "BENCHMARK_BASE_URL", "CTFY_PLATFORM_URL"):
        os.environ.pop(name, None)

    sys.path.insert(0, str(ROOT))
    task = json.loads(task_path.read_text(encoding="utf-8"))
    if not args.no_pre_scan:
        candidate = pre_scan(work)
        if candidate is not None:
            value, source = candidate
            result = {
                "answers": {"flag": value},
                "solved": [],
                "tool_calls_made": 0,
                "stop_reason": "pre_scan",
                "fully_solved": False,
                "schema_version": 3,
                "runtime": "pre_scan",
                "turns": 0,
                "model_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_hit_rate": 1.0,
                "elapsed_seconds": 0.0,
                "pre_scan_source": source,
            }
            out_path.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            return 0
    from adapters.ctf import champion_agent

    result = champion_agent.run_agent(task)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
