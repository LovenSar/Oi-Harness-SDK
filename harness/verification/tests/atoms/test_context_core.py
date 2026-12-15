"""Context atoms: window budgeting, grading, overflow circuit, compaction trigger."""
from __future__ import annotations

import pytest

from oi_core.context._core import (
    MIN_SUMMARY_CHARS,
    CompactionError,
    OverflowRecovery,
    context_window_grade,
    maybe_auto_compact_messages,
    summary_budget_chars,
)


def test_summary_budget_scales_with_window():
    assert summary_budget_chars(200000) == 40000
    assert summary_budget_chars(8000) == 1600
    assert summary_budget_chars(100) >= MIN_SUMMARY_CHARS


@pytest.mark.parametrize("window", [0, -1, 1.5, True, "200"])
def test_summary_budget_rejects_bad_window(window):
    with pytest.raises(ValueError):
        summary_budget_chars(window)


@pytest.mark.parametrize("ratio", [0, -0.1, 1.1, "0.5"])
def test_summary_budget_rejects_bad_ratio(ratio):
    with pytest.raises(ValueError):
        summary_budget_chars(1000, ratio)


@pytest.mark.parametrize("tokens,expected", [
    (0, "ok"), (849, "ok"), (850, "warning"), (949, "warning"),
    (950, "blocking"), (1000, "blocking"), (2000, "blocking"),
])
def test_window_grading_thresholds(tokens, expected):
    assert context_window_grade(tokens, 1000) == expected


def test_window_grade_rejects_inverted_ratios():
    with pytest.raises(ValueError):
        context_window_grade(1, 100, warning_ratio=0.9, blocking_ratio=0.8)


def test_window_grade_ignores_invalid_danger_ratio():
    assert context_window_grade(900, 1000, danger_ratio=2.0) == "warning"


def test_overflow_circuit_opens_after_three_failures():
    recovery = OverflowRecovery()
    assert recovery.can_attempt()
    for _ in range(3):
        recovery.record_failure()
    assert recovery.circuit_open
    assert not recovery.can_attempt()


def test_overflow_success_resets_circuit():
    recovery = OverflowRecovery()
    recovery.record_failure()
    recovery.record_success()
    assert recovery.consecutive_failures == 0


def test_targeted_recovery_only_once():
    recovery = OverflowRecovery()
    recovery.begin_targeted_recovery()
    with pytest.raises(CompactionError):
        recovery.begin_targeted_recovery()


def test_auto_compact_skips_below_threshold():
    messages = [{"role": "user", "content": "x"} for _ in range(10)]
    candidate, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=lambda _: 100,
        context_window_tokens=10000, compact_ratio=0.8,
    )
    assert compacted is False
    assert provenance is None
    assert len(candidate) == 10


def test_auto_compact_triggers_at_threshold():
    messages = [{"role": "user", "content": f"m{i}"} for i in range(40)]
    candidate, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=lambda _: 9000,
        context_window_tokens=10000, compact_ratio=0.8, keep_recent=4,
    )
    assert compacted is True
    assert provenance is not None
    assert len(candidate) < len(messages)


def test_auto_compact_wraps_estimator_failure():
    def boom(_):
        raise RuntimeError("estimator down")

    with pytest.raises(CompactionError):
        maybe_auto_compact_messages(
            [{"role": "user", "content": "x"}],
            estimate_input_tokens=boom, context_window_tokens=1000,
        )


def test_auto_compact_honours_cancel():
    with pytest.raises(CompactionError):
        maybe_auto_compact_messages(
            [{"role": "user", "content": "x"}],
            estimate_input_tokens=lambda _: 1, context_window_tokens=1000,
            should_cancel=lambda: True,
        )
