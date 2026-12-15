"""Usage ledger atoms: provider parsing, per-request snapshot, totals, isolation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time

from oi_core.usage import (
    UsageMeter,
    cache_hit_rate,
    usage_cache_read,
    usage_count,
)


def test_usage_count_takes_first_valid_int():
    assert usage_count({"a": 5, "b": 9}, ("a", "b")) == 5
    assert usage_count({"a": True, "b": 9}, ("a", "b")) == 9
    assert usage_count({"a": -1, "b": 2}, ("a", "b")) == 2
    assert usage_count({}, ("a",)) is None


def test_cache_read_prefers_primary_field():
    assert usage_cache_read({"cached_tokens": 7,
                             "prompt_tokens_details": {"cached_tokens": 9}}) == 7


def test_cache_read_falls_back_to_details():
    assert usage_cache_read({"prompt_tokens_details": {"cached_tokens": 5}}) == 5
    assert usage_cache_read({}) is None


def test_cache_hit_rate_uses_read_and_miss():
    assert cache_hit_rate(30, 70, 100) == 0.3


def test_cache_hit_rate_falls_back_to_input():
    assert cache_hit_rate(30, None, 100) == 0.3


def test_cache_hit_rate_never_guesses():
    assert cache_hit_rate(None, 10, 100) is None
    assert cache_hit_rate(200, None, 100) is None
    assert cache_hit_rate(0, 0, 0) is None


def test_meter_snapshots_one_complete_attempt():
    meter = UsageMeter()
    meter.begin()
    meter.begin_attempt()
    meter.record_usage({"usage": {"prompt_tokens": 100, "completion_tokens": 20,
                                  "cached_tokens": 40}})
    meter.finish_attempt()

    snapshot = meter.snapshot()

    assert snapshot["request_attempts"] == 1
    assert snapshot["input_tokens"] == 100
    assert snapshot["output_tokens"] == 20
    assert snapshot["usage_complete"] is True
    assert snapshot["cache_hit_rate"] == 0.4


def test_missing_output_marks_usage_incomplete():
    meter = UsageMeter()
    meter.begin()
    meter.begin_attempt()
    meter.record_usage({"usage": {"prompt_tokens": 10}})
    meter.finish_attempt()

    snapshot = meter.snapshot()

    assert snapshot["output_tokens"] is None
    assert snapshot["usage_complete"] is False


def test_meter_totals_accumulate_across_requests():
    meter = UsageMeter()
    for _ in range(3):
        meter.begin()
        meter.begin_attempt()
        meter.record_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 2}})
        meter.finish_attempt()

    assert meter.totals() == {"input_tokens": 30, "output_tokens": 6}


def test_summary_reports_cache_only_when_every_report_has_it():
    meter = UsageMeter()
    meter.record_usage({"usage": {"prompt_tokens": 10, "cached_tokens": 5}})
    assert meter.summary()["cache_read_tokens"] == 5
    meter.record_usage({"usage": {"prompt_tokens": 10}})
    assert meter.summary()["cache_read_tokens"] is None


def test_record_before_begin_updates_totals_not_snapshot():
    meter = UsageMeter()
    meter.record_usage({"usage": {"prompt_tokens": 7, "completion_tokens": 3}})

    assert meter.totals() == {"input_tokens": 7, "output_tokens": 3}
    assert meter.snapshot()["request_attempts"] == 0


def test_record_accepts_malformed_payload_without_crashing():
    meter = UsageMeter()
    meter.begin()
    meter.begin_attempt()
    meter.record_usage({})
    meter.record_usage({"usage": None})
    meter.record_usage({"usage": {"prompt_tokens": -5}})
    assert meter.snapshot()["input_tokens"] == 0


def test_meters_do_not_share_totals():
    a, b = UsageMeter(), UsageMeter()
    a.record_usage({"usage": {"prompt_tokens": 5, "completion_tokens": 1}})
    assert b.totals() == {"input_tokens": 0, "output_tokens": 0}


def test_concurrent_totals_are_exact():
    meter = UsageMeter()

    def worker(_):
        for _ in range(100):
            meter.record_usage({"usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    assert meter.totals() == {"input_tokens": 800, "output_tokens": 800}


def test_context_ledgers_are_isolated_between_threads():
    meter = UsageMeter()

    def worker(_):
        meter.begin()
        meter.begin_attempt()
        meter.record_usage({"usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        meter.finish_attempt()
        return meter.snapshot()["input_tokens"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(worker, range(4)))

    assert values == [1, 1, 1, 1]


def test_reset_clears_totals():
    meter = UsageMeter()
    meter.record_usage({"usage": {"prompt_tokens": 5}})
    meter.reset()
    assert meter.totals() == {"input_tokens": 0, "output_tokens": 0}


def test_usage_count_is_cheap():
    payload = {"a": 1, "b": 2, "c": 3}
    started = time.perf_counter()
    for _ in range(500000):
        usage_count(payload, ("x", "a"))
    elapsed = time.perf_counter() - started
    assert elapsed < 1.5
