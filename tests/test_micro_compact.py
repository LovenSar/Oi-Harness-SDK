from __future__ import annotations

import unittest

from agent_runtime.context import (
    MICRO_COMPACT_CLEARED,
    micro_compact_messages,
)


def _ctf_result_block(call_id, name, output, status="success"):
    return (f"[tool_result call_id={call_id} name={name} status={status}]\n{output}")


class MicroCompactTests(unittest.TestCase):
    def test_clears_old_ctf_blocks_but_keeps_recent(self):
        old = _ctf_result_block("c1", "read_file", "x" * 500)
        recent = _ctf_result_block("c2", "bash", "y" * 500)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Result:\n" + old + "\n\n" + recent},
            {"role": "assistant", "content": "DONE"},
        ]
        result, changed, meta = micro_compact_messages(messages, keep_recent=1)
        self.assertTrue(changed)
        self.assertEqual(meta["estimate_source"], "chars_proxy")
        content = result[1]["content"]
        self.assertIn(MICRO_COMPACT_CLEARED, content)
        self.assertIn("call_id=c1", content)
        self.assertNotIn("x" * 500, content)
        self.assertIn("y" * 500, content)

    def test_clears_openai_style_tool_message(self):
        messages = [
            {"role": "tool", "tool_call_id": "c1", "content": "a" * 400},
            {"role": "tool", "tool_call_id": "c2", "content": "b" * 400},
        ]
        result, changed, meta = micro_compact_messages(messages, keep_recent=1)
        self.assertTrue(changed)
        # 长结果清空后保留头部摘录（1eba69f 引入），不再等于纯 cleared。
        self.assertTrue(result[0]["content"].startswith(MICRO_COMPACT_CLEARED))
        self.assertIn("[excerpt]", result[0]["content"])
        self.assertNotIn("a" * 400, result[0]["content"])
        self.assertEqual(result[0]["tool_call_id"], "c1")
        self.assertEqual(result[1]["content"], "b" * 400)

    def test_side_effect_tool_is_not_compacted(self):
        block = _ctf_result_block("c1", "submit_flag", "accepted")
        messages = [{"role": "user", "content": "Result:\n" + block}]
        result, changed, meta = micro_compact_messages(messages, keep_recent=1)
        self.assertFalse(changed)
        self.assertEqual(result, messages)

    def test_message_count_and_call_identity_preserved(self):
        old = _ctf_result_block("c1", "read_file", "x" * 400)
        recent = _ctf_result_block("c2", "bash", "y" * 400)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Result:\n" + old + "\n\n" + recent},
        ]
        result, changed, meta = micro_compact_messages(messages, keep_recent=1)
        self.assertTrue(changed)
        self.assertEqual(len(result), len(messages))
        self.assertIn("call_id=c1", result[1]["content"])
        self.assertIn("name=read_file", result[1]["content"])

    def test_no_compactable_history_returns_unchanged(self):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        result, changed, meta = micro_compact_messages(messages)
        self.assertFalse(changed)
        self.assertEqual(result, messages)


if __name__ == "__main__":
    unittest.main()
