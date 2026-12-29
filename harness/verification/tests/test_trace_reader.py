from __future__ import annotations

import json
import os
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, strategies as st

from oi_core.observability import trace_reader as diagnostics
from oi_core.observability.trace_reader import TraceReader, clean_text, filter_events, panel_text


class DiagnosticsTextTests(unittest.TestCase):
    def test_clean_text_preserves_chinese_and_redacts_controls_and_credentials(self):
        private_key = "-----BEGIN PRIVATE KEY-----\nsecret-body\n-----END PRIVATE KEY-----"
        source = (
            "你好\n\x1b[31m危险\x1b[0m password=plain-pass "
            "OPENAI_API_KEY=env-pass AWS_SECRET_ACCESS_KEY=aws-pass "
            "https://example.test/?access_token=url-pass&view=full "
            "Bearer bearer-pass sk-proj-abcdefghijklmnopqrst " + private_key
        )
        cleaned = clean_text(source)
        self.assertIn("你好\n危险", cleaned)
        for secret in ("plain-pass", "env-pass", "aws-pass", "url-pass", "bearer-pass",
                       "abcdefghijklmnopqrst", "secret-body", "\x1b", "\x1b[31m"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("view=full", cleaned)

    def test_clean_text_removes_controls_inserted_inside_secret_names(self):
        cleaned = clean_text("api_\x00key=hidden sk-\x1b[0mproj-abcdefghijklmnopqrst")
        self.assertNotIn("hidden", cleaned)
        self.assertNotIn("abcdefghijklmnopqrst", cleaned)
        self.assertIn("[已脱敏]", cleaned)

    @given(st.text(max_size=128), st.integers(min_value=0, max_value=256))
    def test_clean_text_property_filters_controls_and_obeys_limit(self, value, limit):
        cleaned = clean_text(value, limit)
        self.assertLessEqual(len(cleaned), limit)
        self.assertTrue(all(
            char in "\n\t" or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
            for char in cleaned))


class TraceReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "runtime.sqlite3"
        self.db_path.touch()

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _page(events, *, cursor, has_more=False, session_id="s1"):
        return {
            "available": True, "session_id": session_id, "events": events,
            "cursor": cursor, "has_more": has_more,
        }

    @staticmethod
    def _event(seq, *, run_id="r1", kind="model_completed", data=None):
        return {
            "seq": seq, "time": 123.5, "run_id": run_id, "turn_id": "t1",
            "turn": 1, "kind": kind, "summary": "UNTRUSTED SUMMARY sk-secret",
            "data": data or {},
        }

    def test_poll_projects_only_allowlisted_fields_and_ignores_raw_summary(self):
        raw = self._event(1, data={
            "input_tokens": 10, "output_tokens": 3, "finish_reason": "stop",
            "text": "private answer", "reasoning": "private thought",
            "arguments": "private arguments", "output_preview": "private output",
            "path": "C:/private/file", "url": "https://host/?token=private",
            "error": "private error", "metrics": {
                "cache_read_tokens": 5, "api_key": "private-key",
            },
        })
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page([raw], cursor=1)) as page_call:
            events = reader.poll()
        self.assertTrue(page_call.call_args.kwargs["from_start"])
        self.assertEqual(events[0]["data"], {
            "input_tokens": 10, "output_tokens": 3, "finish_reason": "stop",
            "metrics": {"cache_read_tokens": 5},
        })
        serialized = json.dumps(events, ensure_ascii=False)
        for secret in ("private answer", "private thought", "private arguments",
                       "private output", "private-key", "private error", "C:/private",
                       "UNTRUSTED", "sk-secret"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(events[0]["level"], "INFO")

    def test_poll_pages_from_start_without_duplicates(self):
        first = self._page([self._event(1), self._event(2)], cursor=2, has_more=True)
        second = self._page([self._event(3)], cursor=3)
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page", side_effect=[first, second]) as call:
            self.assertEqual([event["seq"] for event in reader.poll()], [1, 2])
            self.assertTrue(reader.has_more)
            self.assertEqual([event["seq"] for event in reader.poll()], [3])
            self.assertFalse(reader.has_more)
        self.assertTrue(call.call_args_list[0].kwargs["from_start"])
        self.assertEqual(call.call_args_list[1].kwargs["after"], 2)
        self.assertFalse(call.call_args_list[1].kwargs["from_start"])

    def test_run_filter_is_passed_to_core_and_enforced_on_projection(self):
        raw = [self._event(1, run_id="r1"), self._event(2, run_id="r2")]
        reader = TraceReader(self.db_path, "s1", "r1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=2)) as page_call:
            events = reader.poll()
        self.assertEqual([event["run_id"] for event in events], ["r1"])
        self.assertEqual(page_call.call_args.kwargs["run_id"], "r1")

    def test_unknown_event_keeps_only_safe_metadata(self):
        raw = self._event(7, kind="future_event", data={
            "text": "private text", "path": "C:/private", "count": 3,
        })
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page([raw], cursor=7)):
            event = reader.poll()[0]
        self.assertEqual(event["kind"], "future_event")
        self.assertEqual(event["data"], {})
        self.assertEqual(event["summary"], "未知事件 · 仅保留安全元数据")
        self.assertEqual((event["seq"], event["run_id"], event["turn"]), (7, "r1", 1))

    def test_new_diagnostic_events_keep_counts_and_drop_free_text(self):
        raw = [
            self._event(1, kind="model_attempt", data={
                "scope": "logical", "phase": "started", "request": 4,
                "purpose": "private purpose", "error_category": "private category",
            }),
            self._event(2, kind="model_retry", data={
                "attempt": 4, "next_attempt": 5, "delay_seconds": 0.5,
                "error_category": "private category",
            }),
            self._event(3, kind="control_decision", data={
                "action": "continue", "status": "completed",
                "facts": {"private": "private decision facts"},
            }),
        ]
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=3)):
            events = reader.poll()
        self.assertEqual(events[0]["data"], {"request": 4, "phase": "started", "scope": "logical"})
        self.assertEqual(events[1]["data"], {
            "attempt": 4, "next_attempt": 5, "delay_seconds": 0.5,
        })
        self.assertEqual(events[2]["data"], {"action": "continue", "status": "completed"})
        self.assertNotIn("private", json.dumps(events))

    def test_boundary_prompt_injected_keeps_prompt_and_seconds_without_free_text(self):
        raw = [
            self._event(1, kind="boundary_prompt_injected", data={
                "prompt": "deadline_wrapup", "seconds_left": 600,
                "content": "private prompt text", "error": "private error",
            }),
            self._event(2, kind="boundary_prompt_injected", data={
                "prompt": "private prompt", "seconds_left": "600",
            }),
        ]
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=2)):
            events = reader.poll()
        self.assertEqual(events[0]["data"], {
            "prompt": "deadline_wrapup", "seconds_left": 600,
        })
        self.assertEqual(events[0]["summary"], "已注入边界提示 · 收尾")
        self.assertEqual(events[1]["data"], {})
        self.assertNotIn("private", json.dumps(events))

    def test_runtime_config_keeps_boundary_leads_without_free_text(self):
        raw = [
            self._event(1, kind="runtime_config", data={
                "max_turns": 0, "finalize_lead_seconds": 600,
                "checkpoint_leads_seconds": [2400, 1200],
                "text": "private text", "error": "private error",
            }),
            self._event(2, kind="runtime_config", data={
                "finalize_lead_seconds": -1, "checkpoint_leads_seconds": [],
            }),
            self._event(3, kind="runtime_config", data={
                "checkpoint_leads_seconds": [2400, "1200"],
            }),
        ]
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=3)):
            events = reader.poll()
        self.assertEqual(events[0]["data"], {
            "max_turns": 0, "finalize_lead_seconds": 600,
            "checkpoint_leads_seconds": [2400, 1200],
        })
        self.assertEqual(events[0]["summary"], "运行配置 · 收尾提示 600 秒 · 检查点 2 个")
        self.assertEqual(events[1]["data"], {"checkpoint_leads_seconds": []})
        self.assertEqual(events[1]["summary"], "运行配置 · 检查点 0 个")
        self.assertEqual(events[2]["data"], {})
        self.assertNotIn("private", json.dumps(events))

    def test_hook_guard_events_keep_safe_metadata_without_reason_text(self):
        raw = [
            self._event(1, kind="tool_hook_blocked", data={
                "call_id": "call_1", "name": "bash",
                "reason": "封装完整性检查未通过 private reason sk-secret",
                "text": "private text",
            }),
            self._event(2, kind="stop_hook_reinject", data={
                "reason": "封装完整性检查未通过 private reason",
                "content": "private content",
            }),
        ]
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=2)):
            events = reader.poll()
        self.assertEqual(events[0]["data"], {"call_id": "call_1", "name": "bash"})
        self.assertEqual(events[0]["level"], "WARN")
        self.assertEqual(events[0]["summary"], "工具钩子拦截 · bash")
        self.assertEqual(events[1]["data"], {})
        self.assertEqual(events[1]["level"], "WARN")
        self.assertEqual(events[1]["summary"], "停止钩子阻止结束 · 已重新注入提示")
        self.assertNotIn("private", json.dumps(events))
        self.assertNotIn("sk-secret", json.dumps(events))

    def test_lifecycle_transition_keeps_validated_states_without_free_text(self):
        raw = [
            self._event(1, kind="lifecycle_transition", data={
                "previous": "ModelPending", "target": "ModelStreaming",
                "text": "private text", "error": "private error",
            }),
            self._event(2, kind="lifecycle_transition", data={
                "previous": "ResponseCommitted", "target": "Paused",
                "reason": "private reason sk-secret",
            }),
            self._event(3, kind="lifecycle_transition", data={
                "previous": "PrivateState", "target": "PrivateTarget",
                "reason": "private reason",
            }),
        ]
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=3)):
            events = reader.poll()
        self.assertEqual(events[0]["data"], {
            "previous": "modelpending", "target": "modelstreaming",
        })
        self.assertEqual(events[0]["level"], "DEBUG")
        self.assertEqual(events[0]["summary"], "生命周期转换 · 等待模型 → 模型流式输出")
        self.assertEqual(events[1]["data"], {
            "previous": "responsecommitted", "target": "paused",
        })
        self.assertEqual(events[1]["summary"], "生命周期转换 · 响应已提交 → 已暂停")
        self.assertEqual(events[2]["data"], {})
        self.assertEqual(events[2]["summary"], "生命周期转换 · 状态未知 → 状态未知")
        self.assertNotIn("private", json.dumps(events))
        self.assertNotIn("sk-secret", json.dumps(events))

    def test_phase_timing_keeps_validated_phase_and_duration_without_free_text(self):
        raw = [
            self._event(1, kind="phase_timing", data={
                "phase": "tool_execute", "duration_seconds": 1.2345,
                "turn": 2, "call_count": 3, "compacted": True,
                "text": "private text", "error": "private error sk-secret",
            }),
            self._event(2, kind="phase_timing", data={
                "phase": "private phase", "duration_seconds": -1,
            }),
            self._event(3, kind="phase_timing", data={
                "phase": "settled", "duration_seconds": 0.5,
                "reason": "private reason",
            }),
            self._event(4, kind="phase_timing", data={
                "phase": "tool_execute", "duration_seconds": "fast",
            }),
        ]
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=4)):
            events = reader.poll()
        self.assertEqual(events[0]["data"], {
            "phase": "tool_execute", "duration_seconds": 1.2345,
            "turn": 2, "call_count": 3, "compacted": True,
        })
        self.assertEqual(events[0]["level"], "DEBUG")
        self.assertEqual(events[0]["summary"], "阶段耗时 · 工具执行 · 1.234 秒")
        self.assertEqual(events[1]["data"], {})
        self.assertEqual(events[1]["summary"], "阶段耗时 · 阶段未知 · 耗时未知")
        self.assertEqual(events[2]["data"], {"duration_seconds": 0.5})
        self.assertEqual(events[2]["summary"], "阶段耗时 · 阶段未知 · 0.500 秒")
        self.assertEqual(events[3]["data"], {"phase": "tool_execute"})
        self.assertEqual(events[3]["summary"], "阶段耗时 · 工具执行 · 耗时未知")
        self.assertNotIn("private", json.dumps(events))
        self.assertNotIn("sk-secret", json.dumps(events))

    def test_runs_collects_all_safe_run_ids_in_session_order(self):
        raw = [self._event(1, run_id="r1"), self._event(2, run_id="r1"),
               self._event(3, run_id="r2")]
        reader = TraceReader(self.db_path, "s1", "r1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page(raw, cursor=3)) as page_call:
            self.assertEqual(reader.runs(), ["r1", "r2"])
        self.assertEqual(page_call.call_args.kwargs["run_id"], "")
        self.assertTrue(page_call.call_args.kwargs["from_start"])

    def test_filter_events_supports_chinese_level_kind_turn_run_and_free_terms(self):
        events = [
            {"level": "WARN", "kind": "model_retry", "turn": 2,
             "run_id": "run-a", "summary": "模型请求重试", "data": {}},
            {"level": "INFO", "kind": "model_completed", "turn": 2,
             "run_id": "run-a", "summary": "模型响应完成", "data": {}},
        ]
        self.assertEqual(filter_events(events, "level:警告 kind:model turn:2 run:run- 模型请求"),
                         [events[0]])
        self.assertEqual(filter_events(events, "level:ERROR"), [])

    def test_panels_show_observed_context_budget_and_cache_values(self):
        events = [
            diagnostics._project_event(self._event(1, kind="model_started", data={
                "estimated_request_tokens": 800, "context_window_tokens": 4000,
            })),
            diagnostics._project_event(self._event(2, kind="context_compacted", data={
                "trigger": "auto", "original_message_count": 12,
                "compacted_message_count": 5,
            })),
            diagnostics._project_event(self._event(3, kind="model_completed", data={
                "cache_read_tokens": 120, "cache_hit_rate": 0.25,
            })),
            diagnostics._project_event(self._event(4, kind="budget_snapshot", data={
                "phase": "settled", "max_tokens": 8000, "tokens_used": 400,
                "max_attempts": 10, "attempts_used": 3, "attempts_remaining": 7,
                "tokens_remaining": 7600, "tokens_reserved": 100,
                "input_tokens": 300, "output_tokens": 100,
            })),
        ]
        context = panel_text(events, "context")
        budget = panel_text(events, "budget")
        self.assertIn("800 tokens", context)
        self.assertIn("自动", context)
        self.assertIn("120 tokens", context)
        self.assertIn("0.25", context)
        self.assertIn("400 / 8000", budget)
        self.assertIn("3 / 10", budget)
        self.assertIn("剩余请求次数：7", budget)
        self.assertIn("7600", budget)
        self.assertIn("预留 token：100", budget)
        self.assertIn("输入/输出累计：300 / 100 tokens", budget)
        self.assertIn("未知", panel_text([], "budget"))

    def test_context_compacted_projection_keeps_trigger_metrics_without_free_text(self):
        event = diagnostics._project_event(self._event(1, kind="context_compacted", data={
            "compact_budget_tokens": 500,
            "trigger_tokens": 417,
            "trigger_estimated_tokens": 417,
            "trigger_threshold_tokens": 400,
            "auto_compact_ratio": 0.8,
            "text": "private text",
            "reason": "private reason",
        }))
        data = event["data"]
        self.assertEqual({
            "compact_budget_tokens": data["compact_budget_tokens"],
            "trigger_tokens": data["trigger_tokens"],
            "trigger_estimated_tokens": data["trigger_estimated_tokens"],
            "trigger_threshold_tokens": data["trigger_threshold_tokens"],
            "auto_compact_ratio": data["auto_compact_ratio"],
        }, {
            "compact_budget_tokens": 500,
            "trigger_tokens": 417,
            "trigger_estimated_tokens": 417,
            "trigger_threshold_tokens": 400,
            "auto_compact_ratio": 0.8,
        })
        self.assertNotIn("text", data)
        self.assertNotIn("reason", data)

    def test_failure_is_visible_and_does_not_echo_exception_text(self):
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          side_effect=RuntimeError("sk-secret-private-message")):
            self.assertEqual(reader.poll(), [])
        self.assertIn("失败", reader.error)
        self.assertNotIn("sk-secret", reader.error)

    def test_missing_database_is_not_created(self):
        missing = self.root / "missing.sqlite3"
        reader = TraceReader(missing)
        self.assertEqual(reader.poll(), [])
        self.assertFalse(missing.exists())
        self.assertTrue(reader.error)

    def test_export_creates_new_jsonl_and_refuses_overwrite(self):
        reader = TraceReader(self.db_path, "s1")
        page = self._page([self._event(1, data={"text": "private answer",
                                                "input_tokens": 4})], cursor=1)
        target = self.root / "trace.jsonl"
        with patch.object(diagnostics, "runtime_trace_page", return_value=page):
            self.assertEqual(reader.export(target), 1)
            self.assertEqual(reader.export(target), 0)
        content = target.read_text(encoding="utf-8")
        self.assertIn('"input_tokens":4', content)
        self.assertNotIn("private answer", content)
        self.assertIn("已存在", reader.error)

    @unittest.skipUnless(hasattr(os, "symlink"), "平台不支持符号链接")
    def test_database_symlink_is_rejected(self):
        linked = self.root / "linked.sqlite3"
        try:
            linked.symlink_to(self.db_path)
        except OSError:
            self.skipTest("当前环境不允许创建符号链接")
        reader = TraceReader(linked)
        self.assertEqual(reader.poll(), [])
        self.assertIn("链接", reader.error)

    @unittest.skipUnless(hasattr(os, "symlink"), "平台不支持符号链接")
    def test_export_symlink_is_rejected(self):
        linked = self.root / "linked.jsonl"
        try:
            linked.symlink_to(self.root / "elsewhere.jsonl")
        except OSError:
            self.skipTest("当前环境不允许创建符号链接")
        reader = TraceReader(self.db_path, "s1")
        with patch.object(diagnostics, "runtime_trace_page",
                          return_value=self._page([], cursor=0)):
            self.assertEqual(reader.export(linked), 0)
        self.assertIn("链接", reader.error)


if __name__ == "__main__":
    unittest.main()
