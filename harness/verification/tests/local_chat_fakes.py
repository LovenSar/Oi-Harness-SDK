"""Shared fake agents for local chat tests."""
from __future__ import annotations

import json
import threading


class FakeAgent:
    def __init__(self):
        self.last_reasoning = ""
        self.seen = []

    def llm(self, messages):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        if len(self.seen) == 1:
            self.last_reasoning = "目录里可能有附件"
            return '{"tool":"bash","command":"ls"}', None
        self.last_reasoning = "只有说明文件"
        return "目录里有 README.md", None

    def parse_tool_calls(self, reply):
        if str(reply).startswith("{"):
            try:
                call = json.loads(reply)
            except json.JSONDecodeError:
                call = {}
            return [{"tool": "bash", "command": call.get("command", "ls")}]
        return []

    def parse_tool_call(self, reply):
        calls = self.parse_tool_calls(reply)
        return calls[0] if calls else None

    def run_bash(self, command, timeout=60):
        return "README.md"

    def run_bash_batch(self, commands, timeout=60, work_dir=None, max_parallel=4):
        blocks = []
        for index, item in enumerate(commands):
            command = item.get("command") if isinstance(item, dict) else item
            label = (item.get("label") if isinstance(item, dict) else None) or f"cmd{index + 1}"
            blocks.append(f"=== [{label}] {command[:200]} ===\nran {command}")
        return "\n\n".join(blocks)


class AmbiguousToolEffect(RuntimeError):
    side_effect_unknown = True


class AmbiguousToolAgent(FakeAgent):
    def __init__(self, entered=None, release=None):
        super().__init__()
        self.entered = entered
        self.release = release

    def llm(self, messages):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        return '{"tool":"bash","command":"submit"}', None

    def parse_tool_calls(self, reply):
        return [{"tool": "bash", "command": "submit"}]

    def run_bash(self, command, timeout=60):
        if self.entered:
            self.entered.set()
        if self.release and not self.release.wait(5):
            raise TimeoutError("test tool did not receive release")
        raise AmbiguousToolEffect("connection ended after remote command started")
