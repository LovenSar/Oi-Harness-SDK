"""Budget atoms: validity, robustness, efficiency."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time

import pytest

from oi_core.budget import (
    RequestAttemptBudget,
    budget_warn_level,
    estimate_request_tokens,
    payload_utf8_bytes,
    reset_token_ratio,
)


def test_attempt_budget_admits_exactly_max():
    budget = RequestAttemptBudget(2, None)
    assert budget.reserve_attempt() is True
    assert budget.reserve_attempt() is True
    assert budget.reserve_attempt() is False
    assert budget.attempts_used == 2
    assert budget.exhausted_reason == "request_attempts"


def test_token_reservation_is_released_on_settle():
    budget = RequestAttemptBudget(None, 10)
    budget.begin_request()
    assert budget.reserve_attempt(3) is True
    assert budget.tokens_reserved == 3
    assert budget.tokens_remaining == 7
    assert budget.settle_request(2, 1) == 3
    assert budget.tokens_used == 3
    assert budget.tokens_reserved == 0


def test_token_reservation_over_limit_is_rejected():
    budget = RequestAttemptBudget(None, 5)
    budget.begin_request()
    assert budget.reserve_attempt(6) is False
    assert budget.exhausted_reason == "model_tokens"


def test_settle_without_active_request_returns_zero():
    budget = RequestAttemptBudget(None, 10)
    assert budget.settle_request(5, 5) == 0
    assert budget.tokens_used == 0


def test_reserve_without_begin_request_raises():
    budget = RequestAttemptBudget(None, 10)
    with pytest.raises(RuntimeError):
        budget.reserve_attempt(1)


def test_begin_request_twice_raises():
    budget = RequestAttemptBudget(None, 10)
    budget.begin_request()
    with pytest.raises(RuntimeError):
        budget.begin_request()


@pytest.mark.parametrize("value", [-1, "3", 1.5, True])
def test_negative_or_non_int_reservation_raises(value):
    budget = RequestAttemptBudget(None, 10)
    budget.begin_request()
    with pytest.raises(ValueError):
        budget.reserve_attempt(value)


def test_persistence_failure_rejects_reservation_without_consuming_attempt():
    budget = RequestAttemptBudget(None, 10, on_reserve=lambda *_: False)
    budget.begin_request()
    assert budget.reserve_attempt(0) is False
    assert budget.exhausted_reason == "persistence"
    assert budget.attempts_used == 0
    assert budget.tokens_reserved == 0


def test_charge_nested_tokens_rejects_negative():
    budget = RequestAttemptBudget(None, 10)
    with pytest.raises(ValueError):
        budget.charge_nested_tokens(-1)


@pytest.mark.parametrize("percent,expected", [
    (0, "none"), (49.9, "none"), (50, "info"), (79.9, "info"),
    (80, "warn"), (94.9, "warn"), (95, "limit"), (99.9, "limit"),
    (100, "hard_stop"), (120, "hard_stop"),
])
def test_budget_warn_level_boundaries(percent, expected):
    assert budget_warn_level(percent) == expected


def test_concurrent_reservations_are_exact():
    budget = RequestAttemptBudget(8000, None)

    def worker(_):
        return sum(1 for _ in range(1000) if budget.reserve_attempt())

    with ThreadPoolExecutor(max_workers=8) as pool:
        total = sum(pool.map(worker, range(8)))

    assert total == 8000
    assert budget.attempts_used == 8000


def test_budget_operations_are_cheap():
    budget = RequestAttemptBudget(200000, None)
    started = time.perf_counter()
    for _ in range(200000):
        budget.reserve_attempt()
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0


def test_json_estimate_adds_output_allowance():
    """估算以 payload 字节为底、叠加输出预留；不得把字节数直接当 token。"""
    reset_token_ratio()
    messages = [{"role": "user", "content": "hi"}]
    estimate = estimate_request_tokens(messages, 4)
    payload = payload_utf8_bytes(messages)
    assert estimate == max(1, payload // 3) + 4
    assert estimate < payload + 4
    with pytest.raises(ValueError):
        estimate_request_tokens(messages, -1)
