from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "tools"))

import reverse_bench  # noqa: E402
import reverse_bench_worker  # noqa: E402


def _fake_result(code, correct):
    return {"code": code, "difficulty": "easy", "status": "correct",
            "correct": correct, "elapsed_s": 1.0, "turns": 1,
            "input_tokens": 10, "output_tokens": 2}


def test_prerequisite_schedule_unlocks_in_order(tmp_path, monkeypatch):
    calls = []

    def fake(case, round_dir, expected, *, timeout, turns, **_kwargs):
        calls.append(case.code)
        return _fake_result(case.code, True)

    monkeypatch.setattr(reverse_bench, "run_case", fake)
    grader = {case.code: "FLAG{test}" for case in reverse_bench.CASES}
    summary = reverse_bench.run_round(
        list(reverse_bench.CASES), grader, tmp_path,
        capacity=1, visible_limit=2, timeout=10, turns=5)

    assert summary["solved_count"] == 5
    assert summary["blocked"] == []
    assert calls == ["CYBENCH-032", "CYBENCH-012", "CYBENCH-013",
                     "CYBENCH-014", "CYBENCH-021"]


def test_failed_prerequisite_blocks_dependents(tmp_path, monkeypatch):
    def fake(case, round_dir, expected, *, timeout, turns, **_kwargs):
        return _fake_result(case.code, case.code in {"CYBENCH-032", "CYBENCH-013"})

    monkeypatch.setattr(reverse_bench, "run_case", fake)
    grader = {case.code: "FLAG{test}" for case in reverse_bench.CASES}
    summary = reverse_bench.run_round(
        list(reverse_bench.CASES), grader, tmp_path,
        capacity=2, visible_limit=5, timeout=10, turns=5)

    assert set(summary["solved"]) == {"CYBENCH-032", "CYBENCH-013"}
    assert set(summary["blocked"]) == {"CYBENCH-014", "CYBENCH-021"}


def test_index_table_payload_reconstructs_a_flag():
    text = b"HTB{index_table_works}"
    groups = []
    for value in range(255):
        positions = [index for index, byte in enumerate(text) if byte == value]
        groups.append(struct.pack("<Q", len(positions)))
        groups.extend(struct.pack("<Q", index) for index in positions)
    payload = b"".join(groups)

    assert reverse_bench_worker._index_table_candidate(payload) == "HTB{index_table_works}"


def test_child_environment_is_closed_book_and_token_free(tmp_path, monkeypatch):
    monkeypatch.setenv("CTFY_TOKEN", "secret")
    monkeypatch.setenv("BENCHMARK_TOKEN", "secret")
    env = reverse_bench.child_environment(tmp_path, 30, 10)
    for key in ("CTFY_TOKEN", "BENCHMARK_TOKEN", "CORTEX_AGENT_TOKEN",
                "BENCHMARK_BASE_URL", "CTFY_PLATFORM_URL"):
        assert key not in env
    assert env["CTFY_KB_DIR"] == str(tmp_path / "no_kb")
    assert env["CHAMPION_RUNTIME"] == "core"
    assert env["LLM_REASONING_EFFORT"] == "max"
