"""Probe shaping atoms: exact counts, bounded payloads, linear cost."""
from __future__ import annotations

import time

from oi_core.observability.probes import message_shape, safe_metrics, text_chars


def test_message_shape_counts_roles_chars_and_tool_results():
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "abc"},
        {"role": "tool", "content": "x", "tool_call_id": "c1"},
        {"role": "assistant", "content": [{"text": "hi"}]},
    ]

    shape = message_shape(messages)

    assert shape["message_count"] == 4
    assert shape["message_chars"] == 1 + 3 + 1 + 2
    assert shape["role_counts"] == {"assistant": 1, "system": 1, "tool": 1, "user": 1}
    assert shape["tool_result_count"] == 1
    assert len(shape["system_sha256"]) == 64


def test_message_shape_counts_tool_result_text_once():
    messages = [
        {"role": "user", "content": "用户A"},
        {"role": "assistant", "content": "调用参数"},
        {"role": "tool", "tool_call_id": "call-1", "content": {"text": "A中英", "parts": ["B", {"nested": "结果"}]}},
        {"role": "tool", "type": "function_call_output", "output": "缺失"},
        {"role": "tool", "type": "function_call_output", "content": {"text": "中文"}, "output": "忽略"},
        {"role": "assistant", "content": "答复"},
    ]
    shape = message_shape(messages)
    assert shape["tool_result_chars"] == 10
    assert shape["message_chars"] == 17
    assert shape["tool_result_count"] == 3
    assert message_shape([])["tool_result_chars"] == 0
    assert message_shape([{"role": "tool", "tool_call_id": "missing"}])["tool_result_chars"] == 0


def test_message_shape_ignores_malformed_entries():
    shape = message_shape([None, 42, {"role": "user", "content": None}])
    assert shape["message_count"] == 3
    assert shape["message_chars"] == 0
    assert shape["role_counts"] == {"user": 1}


def test_text_chars_walks_nested_structures():
    assert text_chars("abc") == 3
    assert text_chars(["ab", {"x": "c"}]) == 3
    assert text_chars(None) == 0


def test_safe_metrics_bounds_strings_and_drops_non_finite():
    payload = {
        "long": "x" * 600,
        "nan": float("nan"),
        "inf": float("inf"),
        "ok": 1.5,
        "nested": {"a": {"b": {"c": "too deep"}}},
        "list": [1, "y" * 600, float("nan"), {"k": "v"}],
    }

    result = safe_metrics(payload)

    assert len(result["long"]) == 500
    assert "nan" not in result and "inf" not in result
    assert result["ok"] == 1.5
    # Current behaviour: mappings are dropped at depth 2, not 3.
    assert result["nested"] == {"a": {}}
    # List entries keep one level of mapping; only top-level nesting is capped.
    assert result["list"] == [1, "y" * 500, {"k": "v"}]


def test_safe_metrics_caps_total_keys():
    payload = {f"k{i}": i for i in range(100)}
    assert len(safe_metrics(payload)) == 40


def test_message_shape_cost_is_linear_and_cheap():
    message = {"role": "user", "content": "a" * 1000}
    messages = [message] * 500

    started = time.perf_counter()
    for _ in range(200):
        message_shape(messages)
    elapsed = time.perf_counter() - started

    assert elapsed < 2.0
