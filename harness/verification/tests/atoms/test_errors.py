"""Error atoms: kind normalization and retry metadata."""
from __future__ import annotations

import pytest

from oi_core.errors import ModelErrorKind, ModelRequestError


def test_all_documented_kinds_exist():
    expected = {
        "authentication", "rate_limit", "timeout", "connection", "server",
        "context_limit", "invalid_request", "protocol", "incomplete_response",
        "budget_exceeded", "deadline_exceeded", "quota_exhausted", "unknown",
    }
    assert {kind.value for kind in ModelErrorKind} == expected


def test_unknown_kind_normalizes_instead_of_raising():
    error = ModelRequestError("x", kind="not-a-kind")
    assert error.kind is ModelErrorKind.UNKNOWN


def test_known_kind_is_preserved():
    error = ModelRequestError("x", kind="rate_limit")
    assert error.kind is ModelErrorKind.RATE_LIMIT


def test_retryable_is_coerced_to_bool():
    assert ModelRequestError("x", retryable=1).retryable is True
    assert ModelRequestError("x", retryable=None).retryable is False


def test_metadata_is_preserved():
    error = ModelRequestError("x", kind="timeout", status_code=504, retry_after=2.5)
    assert error.status_code == 504
    assert error.retry_after == 2.5


@pytest.mark.parametrize("value", [-1, 1.5, "2"])
def test_bad_request_attempts_raise(value):
    with pytest.raises(ValueError):
        ModelRequestError("x", request_attempts=value)


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
def test_negative_token_counts_raise(field):
    with pytest.raises(ValueError):
        ModelRequestError("x", **{field: -1})


def test_error_message_is_kept():
    assert str(ModelRequestError("boom")) == "boom"
