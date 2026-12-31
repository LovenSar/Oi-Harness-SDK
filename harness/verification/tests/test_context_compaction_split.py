"""上下文压缩拆分回归：空历史、全员可压缩、预算不足、净省回滚、保留最近消息。

守护行为：拆分只改代码结构，不改消息数量与顺序、保留/清除规则、token 预算、
净省门槛、回滚条件与摘要生成位置。每个用例都从公开入口断言可见结果。
"""
from __future__ import annotations

import hashlib
import json

from oi_core.context import (
    MICRO_COMPACT_CLEARED,
    SUMMARY_PREFIX,
    compact_messages,
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
)

SUMMARY_CHARS = 300
TOOL_SUCCESS_REMINDER = "工具结果已成功记录，除非验收明确要求重试，不要重复同一工具调用"
TOOL_PATH_SUCCESS_REMINDER = "工具正文未保留时按授权路径重读恢复证据；路径列表不是文件内容"
TOOL_DIGEST_PREFIX = "- 工具结果证据："


def _assistant_history(count: int) -> list[dict]:
    return [{"role": "assistant", "content": f"step-{index} " + "x" * 40}
            for index in range(count)]


def _tail_after_summary(compacted: list[dict]) -> list[dict]:
    index = next(
        (position for position, item in enumerate(compacted)
         if isinstance(item, dict)
         and str(item.get("content") or "").startswith(SUMMARY_PREFIX)),
        -1,
    )
    return compacted[index + 1:]


# ---------- 空历史 ----------


def test_empty_history_is_unchanged_at_every_entry_point():
    assert compact_messages([], max_messages=0) == ([], "")
    assert compact_messages_to_fit([], lambda _messages, _output: True) == (
        [], False, None)
    assert maybe_auto_compact_messages(
        [], estimate_input_tokens=lambda _messages: 10,
        context_window_tokens=100,
    ) == ([], False, None)

    result, changed, meta = micro_compact_messages([])
    assert result == []
    assert changed is False
    assert meta["rolled_back"] is False
    assert meta["net_saved_tokens"] == 0


# ---------- 全部可压缩 ----------


def test_all_messages_compressible_fold_into_one_summary():
    messages = _assistant_history(6)

    compacted, summary = compact_messages(
        messages, max_messages=2, keep_recent=2, summary_chars=SUMMARY_CHARS)

    # 没有 system 前缀、首条不是 user：全部历史进入折叠，只留摘要与最近 2 条。
    assert len(compacted) == 3
    assert compacted[0] == {"role": "user", "content": summary}
    assert summary.startswith(SUMMARY_PREFIX)
    assert compacted[1:] == messages[-2:]
    assert all(message not in compacted for message in messages[:4])


def test_all_tool_results_compressible_clear_every_old_result():
    messages = [
        {"role": "tool", "tool_call_id": f"c{index}", "name": "read_file",
         "content": "r" * 400}
        for index in range(4)
    ]

    compacted, changed, meta = micro_compact_messages(messages, keep_recent=1)

    assert changed is True
    assert len(compacted) == len(messages)
    assert meta["rolled_back"] is False
    for index in range(3):
        assert MICRO_COMPACT_CLEARED in compacted[index]["content"]
        assert compacted[index]["tool_call_id"] == messages[index]["tool_call_id"]
    assert compacted[3]["content"] == messages[3]["content"]


def test_successful_tool_result_adds_budgeted_reminder_without_copying_output():
    for status in (None, "completed", "success", "ok"):
        output = f"secret-tool-output-{status or 'default'}"
        result = {
            "role": "tool",
            "tool_call_id": "c1",
            "content": output,
        }
        if status is not None:
            result["status"] = status
        messages = [
            {"role": "user", "content": "task"},
            {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function"}]},
            result,
            {"role": "assistant", "content": "ordinary history " + "x" * 300},
            {"role": "user", "content": "recent request"},
            {"role": "assistant", "content": "latest answer"},
        ]

        _, summary = compact_messages(
            messages, max_messages=3, keep_recent=2, summary_chars=128)

        assert summary.splitlines()[-1] == TOOL_SUCCESS_REMINDER
        assert output not in summary
        assert len(summary) <= 128


def test_successful_tool_names_are_unique_ordered_and_budgeted():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "tool", "name": "alpha", "content": "secret-alpha",
         "output": "secret-output", "path": "C:\\secret\\alpha"},
        {"role": "tool", "name": "beta", "content": "secret-beta",
         "output": "secret-output-2", "path": "C:\\secret\\beta"},
        {"role": "tool", "name": "alpha", "content": "secret-alpha-again"},
        {"role": "tool", "name": "  ", "content": "blank-name"},
        {"role": "tool", "name": None, "content": "missing-name"},
        {"role": "tool", "name": 7, "content": "non-string-name"},
        {"role": "user", "content": "recent request"},
    ]

    _, summary = compact_messages(
        messages, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    lines = summary.splitlines()
    alpha = "- 已完成工具：alpha"
    beta = "- 已完成工具：beta"
    assert lines.count(alpha) == 1
    assert lines.count(beta) == 1
    assert lines.index(alpha) < lines.index(beta)
    assert summary.splitlines()[-1] == TOOL_SUCCESS_REMINDER
    for secret in (
            "secret-alpha", "secret-output", "C:\\secret\\alpha",
            "secret-beta", "secret-output-2", "C:\\secret\\beta"):
        assert secret not in summary
    assert len(summary) <= SUMMARY_CHARS


def test_successful_tool_paths_project_only_authorized_call_arguments():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "tool_calls": [
            {"id": "c1", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": "workspace/a.txt"}),
            }},
            {"id": "c2", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": r"C:\secret\abs.txt"}),
            }},
            {"id": "c3", "type": "function", "function": {
                "name": "read_file",
                "arguments": {"path": "workspace/failed.txt"},
            }},
            {"id": "c4", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": "/tmp/abs.txt"}),
            }},
        ]},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "status": "completed", "content": "file body"},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "status": "completed", "content": "output C:\\secret\\abs.txt",
         "path": r"C:\secret\abs.txt"},
        {"role": "tool", "tool_call_id": "c3", "name": "read_file",
         "status": "failed", "content": "failure output"},
        {"role": "tool", "tool_call_id": "c4", "name": "read_file",
         "status": "completed", "content": "absolute file body"},
        {"role": "tool", "tool_call_id": "missing", "name": "read_file",
         "status": "completed", "content": "unauthorized output",
         "path": "workspace/not-authorized.txt"},
        {"role": "user", "content": "recent request"},
    ]

    _, summary = compact_messages(
        messages, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    assert summary.count("- 已完成授权文件路径：workspace/a.txt") == 1
    assert "- 已完成工具：read_file" in summary
    assert r"C:\secret\abs.txt" not in summary
    assert "/tmp/abs.txt" not in summary
    assert "- 已完成授权文件路径：workspace/failed.txt" not in summary
    assert "- 已完成授权文件路径：workspace/not-authorized.txt" not in summary
    assert "output C:" not in summary
    assert len(summary) <= SUMMARY_CHARS


def test_successful_tool_result_projects_digest_without_body_or_result_path():
    body = "secret body with a result path workspace/spoof.txt"
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "tool_calls": [{
            "id": "c1", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": "workspace/a.txt"}),
            },
        }]},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "status": "completed", "content": body,
         "path": "workspace/spoof.txt"},
        {"role": "user", "content": "recent request"},
    ]

    _, summary = compact_messages(
        messages, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)
    expected = hashlib.sha256(body.encode("utf-8")).hexdigest()

    assert f"{TOOL_DIGEST_PREFIX}read_file sha256={expected} chars={len(body)}" in summary
    assert body not in summary
    assert "workspace/spoof.txt" not in summary
    assert len(summary) <= SUMMARY_CHARS


def test_unmatched_successful_tool_result_never_projects_digest():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "tool", "tool_call_id": "missing", "name": "read_file",
         "status": "completed", "content": "secret body"},
        {"role": "user", "content": "recent request"},
    ]

    _, summary = compact_messages(
        messages, max_messages=1, keep_recent=1, summary_chars=SUMMARY_CHARS)

    assert TOOL_DIGEST_PREFIX not in summary
    assert summary.splitlines()[-1] == TOOL_SUCCESS_REMINDER


def test_malformed_old_tool_digest_is_not_retained():
    old_summary = (
        "[COMPACTED CONTEXT]\n"
        "- 工具结果证据：read_file sha256=not-a-digest chars=11\n")
    messages = [
        {"role": "user", "content": "task"},
        {"role": "user", "content": old_summary},
        {"role": "assistant", "content": "new evidence"},
        {"role": "user", "content": "recent request"},
    ]

    _, summary = compact_messages(
        messages, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    assert "sha256=not-a-digest" not in summary
    assert TOOL_DIGEST_PREFIX not in summary


def test_responses_function_call_output_projects_digest():
    output = "responses output body"
    messages = [
        {"role": "user", "content": "task"},
        {"type": "function_call", "call_id": "r1", "name": "read_file",
         "arguments": json.dumps({"path": "workspace/a.txt"})},
        {"type": "function_call_output", "call_id": "r1",
         "status": "completed", "output": output},
        {"role": "user", "content": "recent request"},
    ]

    _, summary = compact_messages(
        messages, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)
    expected = hashlib.sha256(output.encode("utf-8")).hexdigest()

    assert (
        f"{TOOL_DIGEST_PREFIX}read_file sha256={expected} chars={len(output)}"
        in summary
    )


def test_path_reread_reminder_is_one_shot_across_later_compaction():
    initial = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "tool_calls": [{
            "id": "c1", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": "workspace/a.txt"}),
            },
        }]},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "status": "completed", "content": "body"},
        {"role": "user", "content": "recent request"},
    ]
    compacted, _ = compact_messages(
        initial, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)
    _, summary = compact_messages(
        compacted + [
            {"role": "assistant", "content": "more history"},
            {"role": "user", "content": "new request"},
        ],
        max_messages=2,
        keep_recent=1,
        summary_chars=SUMMARY_CHARS,
    )

    assert TOOL_SUCCESS_REMINDER in summary
    assert TOOL_PATH_SUCCESS_REMINDER not in summary


def test_repeated_success_for_known_path_does_not_restore_reread_reminder():
    initial = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "tool_calls": [{
            "id": "c1", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": "workspace/a.txt"}),
            },
        }]},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "status": "completed", "content": "body"},
        {"role": "user", "content": "recent request"},
    ]
    compacted, _ = compact_messages(
        initial, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)
    repeated = compacted + [
        {"role": "assistant", "tool_calls": [{
            "id": "c2", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": "workspace/a.txt"}),
            },
        }]},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "status": "completed", "content": "body again"},
        {"role": "user", "content": "new request"},
    ]
    _, summary = compact_messages(
        repeated, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    assert TOOL_SUCCESS_REMINDER in summary
    assert TOOL_PATH_SUCCESS_REMINDER not in summary


def test_repeated_compaction_deduplicates_tool_path_evidence_with_budget():
    initial = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file",
                         "arguments": {"path": "workspace/a.txt"}},
        }]},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "status": "completed", "content": "first body"},
        {"role": "user", "content": "recent request"},
    ]
    compacted, _ = compact_messages(
        initial, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    repeated = compacted + [
        {"role": "assistant", "tool_calls": [{
            "id": "c2", "type": "function",
            "function": {"name": "read_file",
                         "arguments": {"path": "workspace/a.txt"}},
        }]},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "status": "completed", "content": "second body"},
        {"role": "assistant", "tool_calls": [{
            "id": "c3", "type": "function",
            "function": {"name": "read_file",
                         "arguments": {"path": "workspace/b.txt"}},
        }]},
        {"role": "tool", "tool_call_id": "c3", "name": "read_file",
         "status": "completed", "content": "third body"},
        {"role": "user", "content": "new recent request"},
    ]
    _, summary = compact_messages(
        repeated, max_messages=2, keep_recent=1, summary_chars=128)

    paths = [line for line in summary.splitlines()
             if line.startswith("- 已完成授权文件路径：")]
    assert paths == [
        "- 已完成授权文件路径：workspace/a.txt",
        "- 已完成授权文件路径：workspace/b.txt",
    ]
    assert summary.count("- 已完成工具：read_file") == 1
    assert len(summary) <= 128


def test_failed_tool_results_never_add_success_reminder():
    cases = [
        {"status": "failed"},
        {"status": "rejected"},
        {"status": "error"},
        {"status": "cancelled"},
        {"status": "timeout"},
        {"is_error": True},
        {"error": None},
    ]
    for details in cases:
        result = {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "tool failure output",
            **details,
        }
        messages = [
            {"role": "user", "content": "task"},
            {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function"}]},
            result,
            {"role": "assistant", "content": "ordinary history"},
            {"role": "user", "content": "recent request"},
        ]

        _, summary = compact_messages(
            messages, max_messages=3, keep_recent=1, summary_chars=SUMMARY_CHARS)

        assert TOOL_SUCCESS_REMINDER not in summary


def test_failed_tool_result_names_never_add_name_evidence():
    cases = [
        {"status": "failed"},
        {"status": "rejected"},
        {"is_error": True},
        {"error": "denied"},
    ]
    messages = [{"role": "user", "content": "task"}]
    for index, details in enumerate(cases):
        messages.append({
            "role": "tool", "name": f"blocked-{index}",
            "content": "failure output", **details,
        })
    messages.append({"role": "user", "content": "recent request"})

    _, summary = compact_messages(
        messages, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    assert all(f"- 已完成工具：blocked-{index}" not in summary
               for index in range(len(cases)))
    assert TOOL_SUCCESS_REMINDER not in summary


def test_repeated_compaction_parses_and_deduplicates_tool_name_evidence():
    initial = [
        {"role": "user", "content": "task"},
        {"role": "tool", "name": "alpha", "content": "secret-alpha"},
        {"role": "tool", "name": "beta", "content": "secret-beta"},
        {"role": "user", "content": "recent request"},
    ]
    compacted, _ = compact_messages(
        initial, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    repeated = compacted + [
        {"role": "tool", "name": "beta", "content": "secret-beta-again"},
        {"role": "tool", "name": "gamma", "content": "secret-gamma"},
        {"role": "user", "content": "new recent request"},
    ]
    _, summary = compact_messages(
        repeated, max_messages=2, keep_recent=1, summary_chars=SUMMARY_CHARS)

    lines = summary.splitlines()
    names = [line for line in lines if line.startswith("- 已完成工具：")]
    assert names == [
        "- 已完成工具：alpha",
        "- 已完成工具：beta",
        "- 已完成工具：gamma",
    ]
    assert summary.count("工具结果已成功记录") == 1
    assert "secret-alpha" not in summary
    assert "secret-beta-again" not in summary
    assert "secret-gamma" not in summary
    assert len(summary) <= SUMMARY_CHARS


def test_tool_call_and_result_are_retained_as_one_tail_group():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "old context"},
        {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
    ]

    compacted, summary = compact_messages(
        messages,
        max_messages=1,
        keep_recent=1,
        summary_chars=SUMMARY_CHARS,
        retain_tail_group=True,
    )

    assert summary.startswith(SUMMARY_PREFIX)
    assert compacted[-2:] == messages[-2:]
    assert compacted[-2]["tool_calls"][0]["id"] == compacted[-1]["tool_call_id"]


# ---------- 预算不足 ----------


def test_compact_to_fit_exhausts_keep_ladder_when_budget_never_met():
    messages = _assistant_history(8)
    attempts: list[int] = []

    def never_fits(candidate, _output_tokens):
        attempts.append(len(candidate))
        return False

    compacted, changed, provenance = compact_messages_to_fit(
        messages, never_fits, summary_chars=SUMMARY_CHARS)

    assert changed is True
    assert provenance is not None
    # 预算始终不够：压缩走到最后一级 keep_recent=1，只保留最新一条原文。
    assert len(compacted) < len(messages)
    assert compacted[-1] == messages[-1]
    assert compacted[-2]["content"].startswith(SUMMARY_PREFIX)
    assert max(attempts) == len(messages)


def test_auto_compact_stops_at_pass_limit_when_target_never_reached():
    messages = [{"role": "user", "content": f"m{index} " + "x" * 20}
                for index in range(25)]

    def always_hot(_candidate):
        return 200

    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=always_hot,
        context_window_tokens=100, compact_ratio=0.8, summary_chars=SUMMARY_CHARS)

    assert compacted is True
    assert provenance["fold_passes"] == provenance["pass_limit"]
    assert provenance["hit_pass_limit"] is True
    assert result[-1] == messages[-1]


# ---------- 净省不足回滚 ----------


def test_micro_compact_rolls_back_when_net_savings_below_threshold():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "a" * 2000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "b" * 400},
    ]

    def estimator(candidate):
        # 压缩前 1000 token，压缩后 999 token，净省 1，远低于 256。
        return 1000 if len(candidate[0]["content"]) > 1000 else 999

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)

    assert changed is False
    assert result == messages
    assert meta["rolled_back"] is True
    assert meta["estimate_source"] == "estimator"
    assert meta["net_saved_tokens"] == 1


def test_micro_compact_keeps_change_when_savings_meet_threshold():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "a" * 2000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "b" * 400},
    ]

    def estimator(candidate):
        return 1000 if len(candidate[0]["content"]) > 1000 else 500

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)

    assert changed is True
    assert meta["rolled_back"] is False
    assert meta["net_saved_tokens"] == 500
    assert result[0]["content"] != messages[0]["content"]


# ---------- 保留最近消息 ----------


def test_count_mode_retains_recent_messages_verbatim_in_order():
    messages = _assistant_history(10)

    compacted, summary = compact_messages(
        messages, max_messages=3, keep_recent=4, summary_chars=SUMMARY_CHARS)

    assert summary.startswith(SUMMARY_PREFIX)
    assert compacted[0] == {"role": "user", "content": summary}
    assert _tail_after_summary(compacted) == messages[-4:]


def test_token_budget_mode_retains_only_tail_within_budget():
    messages = _assistant_history(10)

    compacted, summary = compact_messages(
        messages, max_messages=3, keep_recent=4, summary_chars=SUMMARY_CHARS,
        keep_recent_tokens=20)

    assert summary.startswith(SUMMARY_PREFIX)
    assert _tail_after_summary(compacted) == messages[-1:]


def test_auto_compact_retains_recent_messages_and_records_kept_count():
    messages = [{"role": "user", "content": f"m{index} " + "x" * 20}
                for index in range(25)]

    def estimator(candidate):
        return 90 if len(candidate) > 15 else 30

    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=estimator,
        context_window_tokens=100, compact_ratio=0.8, summary_chars=SUMMARY_CHARS)

    assert compacted is True
    assert _tail_after_summary(result) == messages[-12:]
    assert provenance["kept_message_count"] == 12
    assert provenance["fold_passes"] == 1


def test_micro_compact_retains_latest_results_untouched():
    messages = [
        {"role": "tool", "tool_call_id": f"c{index}", "name": "bash",
         "content": "z" * 400}
        for index in range(5)
    ]

    compacted, changed, _ = micro_compact_messages(messages, keep_recent=2)

    assert changed is True
    assert compacted[-2:] == messages[-2:]
    assert compacted[:3][0]["content"].startswith(MICRO_COMPACT_CLEARED)
