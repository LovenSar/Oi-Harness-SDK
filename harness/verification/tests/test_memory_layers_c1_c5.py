"""C1-C5 记忆层级、索引、保存原则、过期与跨会话用户记忆。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

from oi_core.memory import (
    MEMORY_SCOPES,
    MemoryEntry,
    MemoryRejected,
    MemoryStore,
    check_save_principle,
    render_memory_index,
)


class _Clock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class MemoryLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.clock = _Clock()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_layers_merge_user_project_session_in_order(self) -> None:
        store = MemoryStore(self.root, session_id="s1", clock=self.clock)
        store.remember("user", "tone", "prefer direct answers", kind="user")
        store.remember("project", "tone", "project uses Chinese", kind="project")
        store.remember("session", "goal", "finish matrix", kind="feedback")
        recalled = store.recall()
        self.assertEqual(set(recalled), {"tone", "goal"})
        self.assertEqual(recalled["tone"].scope, "project")
        self.assertEqual(recalled["tone"].content, "project uses Chinese")
        self.assertEqual(recalled["goal"].scope, "session")
        self.assertEqual(set(MEMORY_SCOPES), {"user", "project", "session"})

    def test_cross_session_user_memory_survives_new_session(self) -> None:
        first = MemoryStore(self.root, session_id="s1", clock=self.clock)
        first.remember("user", "lang", "中文回答", kind="user")
        first.remember("session", "scratch", "session only note", kind="feedback")
        second = MemoryStore(self.root, session_id="s2", clock=self.clock)
        recalled = second.recall()
        self.assertIn("lang", recalled)
        self.assertEqual(recalled["lang"].content, "中文回答")
        self.assertNotIn("scratch", recalled)

    def test_save_principle_rejects_derived_secret_and_empty(self) -> None:
        store = MemoryStore(self.root, clock=self.clock)
        for content in ("", "   ", "/etc/passwd", "curl -s http://x",
                        "password=hunter2", "api_key=abcdef123456",
                        "sk-abcdefghijklmnopqrst"):
            with self.assertRaises(MemoryRejected, msg=content):
                store.remember("project", "bad", content)
        self.assertEqual(check_save_principle(""), "empty")
        self.assertEqual(check_save_principle("/tmp/a/b"), "derivable")
        self.assertEqual(check_save_principle("password=hunter2"),
                         "credential_like")
        saved = store.remember("project", "decision", "use sqlite for durable state",
                               kind="project", tags=("arch", "arch"))
        self.assertEqual(saved.tags, ("arch",))

    def test_expiry_filters_reads_and_prunes(self) -> None:
        store = MemoryStore(self.root, clock=self.clock)
        store.remember("project", "fresh", "still valid", ttl_seconds=100)
        store.remember("project", "expired", "short lived", ttl_seconds=10)
        self.assertEqual({e.key for e in store.entries()}, {"fresh", "expired"})
        self.clock.value += 11
        self.assertEqual({e.key for e in store.entries()}, {"fresh"})
        self.assertNotIn("expired", store.recall())
        self.assertEqual({e.key for e in store.entries(include_expired=True)},
                         {"fresh", "expired"})
        self.assertEqual(store.prune_expired(), 1)
        self.assertTrue(store.entries(include_expired=True)[0].key == "fresh")
        self.clock.value += 1000
        self.assertEqual(store.recall(), {})

    def test_render_prompt_budget_and_scope_headers(self) -> None:
        store = MemoryStore(self.root, clock=self.clock, max_prompt_chars=120)
        store.remember("user", "tone", "direct", kind="user")
        store.remember("project", "target", "service at internal host", kind="project")
        text = store.render_prompt(max_chars=64)
        self.assertLessEqual(len(text), 64)
        self.assertIn("USER MEMORY", text)
        self.assertIn("truncated", text)

    def test_per_scope_cap_evicts_oldest(self) -> None:
        store = MemoryStore(self.root, clock=self.clock, max_entries_per_scope=2)
        for index in range(4):
            self.clock.value += 1
            store.remember("project", f"k{index}", f"fact number {index}")
        keys = {entry.key for entry in store.entries("project")}
        self.assertEqual(keys, {"k2", "k3"})

    @given(
        rows=st.lists(
            st.tuples(st.sampled_from(MEMORY_SCOPES),
                      st.text(alphabet="abcdefghijklmnop", min_size=1, max_size=8),
                      st.text(alphabet=" 日本語abcdef", min_size=1, max_size=80)),
            max_size=30),
        max_lines=st.integers(min_value=1, max_value=10),
        max_bytes=st.integers(min_value=160, max_value=600),
    )
    @settings(max_examples=80, deadline=None)
    def test_index_dual_cap_never_exceeds_limits(self, rows, max_lines: int,
                                                 max_bytes: int) -> None:
        entries = []
        for scope, key, content in rows:
            entries.append(MemoryEntry(scope=scope, key=key,
                                       content=content.strip() or "x"))
        rendered = render_memory_index(entries, max_lines=max_lines,
                                       max_bytes=max_bytes)
        entry_lines = [line for line in rendered.splitlines()
                       if line.startswith("- [")]
        self.assertLessEqual(len(entry_lines), max_lines)
        self.assertLessEqual(len(rendered.encode("utf-8")), max_bytes)

    def test_index_tiny_byte_caps_still_bounded(self) -> None:
        entries = [MemoryEntry(scope="user", key="k", content="中文内容" * 10)]
        for cap in range(1, 140):
            rendered = render_memory_index(entries, max_lines=5, max_bytes=cap)
            self.assertLessEqual(len(rendered.encode("utf-8")), cap)


if __name__ == "__main__":
    unittest.main()