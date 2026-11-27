"""尺子校准：bytes→token 比例回填与兜底口径。

职责：锁住 estimate_request_tokens 的两条路径——无样本时按字节兜底、
有样本时按校准比例折算，以及异常样本不入池。
契约：每条用例独立 reset 进程级样本池，避免互相污染。
"""
from __future__ import annotations

import pytest

from oi_core.budget import (
    estimate_request_tokens,
    payload_utf8_bytes,
    record_provider_tokens,
    reset_token_ratio,
    token_ratio,
)


MESSAGES = [{"role": "user", "content": "a" * 3000}]


@pytest.fixture(autouse=True)
def _clean_ratio():
    reset_token_ratio()
    yield
    reset_token_ratio()


def test_uncalibrated_uses_bytes_fallback():
    """无校准样本时按 字节//3 兜底，不得把字节数直接当 token。"""
    tokens = estimate_request_tokens(MESSAGES, 0)
    raw_bytes = payload_utf8_bytes(MESSAGES)
    assert tokens == max(1, raw_bytes // 3)
    assert tokens < raw_bytes


def test_calibrated_ratio_scales_estimate():
    """一次真实回执即可把比例拉到位，估算随之缩放。"""
    raw_bytes = payload_utf8_bytes(MESSAGES)
    assert record_provider_tokens(raw_bytes, raw_bytes // 4) is True
    expected_ratio = (raw_bytes // 4) / raw_bytes
    assert token_ratio() == pytest.approx(expected_ratio, rel=1e-9)
    assert estimate_request_tokens(MESSAGES, 0) == int(raw_bytes * expected_ratio)


def test_output_allowance_added_on_top():
    """输出预留是叠加项，不参与比例折算。"""
    raw_bytes = payload_utf8_bytes(MESSAGES)
    record_provider_tokens(raw_bytes, raw_bytes // 4)
    base = estimate_request_tokens(MESSAGES, 0)
    assert estimate_request_tokens(MESSAGES, 100) == base + 100


def test_out_of_range_samples_rejected():
    """比例越界（小于 0.05 或大于 2.0）的样本必须丢弃，不污染中位数。"""
    raw_bytes = payload_utf8_bytes(MESSAGES)
    assert record_provider_tokens(raw_bytes, 1) is False
    assert record_provider_tokens(raw_bytes, raw_bytes * 3) is False
    assert token_ratio() is None


def test_illegal_arguments_rejected():
    """负数或非整数参数一律拒绝，不抛异常。"""
    assert record_provider_tokens(0, 100) is False
    assert record_provider_tokens(-1, 100) is False
    assert record_provider_tokens(1000, -1) is False
    assert record_provider_tokens(1000, "100") is False


def test_median_resists_single_outlier():
    """中位数抗单次异常：一个极端样本不应整体带偏。"""
    raw_bytes = payload_utf8_bytes(MESSAGES)
    normal = (raw_bytes // 4) / raw_bytes
    for _ in range(3):
        record_provider_tokens(raw_bytes, raw_bytes // 4)
    record_provider_tokens(raw_bytes, int(raw_bytes * 1.9))
    assert token_ratio() == pytest.approx(normal, rel=1e-9)


def test_estimate_requires_non_negative_output():
    """契约：输出预留必须是非负整数。"""
    with pytest.raises(ValueError):
        estimate_request_tokens(MESSAGES, -1)
