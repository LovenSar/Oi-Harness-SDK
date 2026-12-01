"""A resumed local chat session folds an oversized history before its first request."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))
import local_chat  # noqa: E402

from agent_runtime.budget import estimate_request_tokens  # noqa: E402
from agent_runtime.storage import SQLiteRuntimeStore  # noqa: E402
from local_chat_fakes import FakeAgent  # noqa: E402
from oi_core.budget import reset_token_ratio  # noqa: E402

SYSTEM_MARKER = "SYSTEM MARKER: resume context"
TASK_MARKER = "TASK MARKER: investigate the resumed challenge"
FLAG_MARKER = "flag{resume_context_marker_1234}"
NOTES_MARKER = "notes.md: Confirmed upload endpoint; Next: exploit it"
RECENT_MARKER = "RECENT MARKER: the latest observed progress"


def build_history() -> list[dict]:
    messages = [{"role": "system", "content": SYSTEM_MARKER},
                {"role": "user", "content": TASK_MARKER}]
    for index in range(80):
        content = (f"old tool output contains {FLAG_MARKER}" if index == 10
                   else f"history line {index} " + ("x" * 600))
        messages.append({"role": "assistant" if index % 2 == 0 else "user",
                         "content": content})
    messages.append({"role": "assistant",
                     "content": NOTES_MARKER + " | " + RECENT_MARKER})
    return messages


class ResumeContextTests(unittest.TestCase):
    def setUp(self):
        # The bytes-to-token calibration pool is process-wide: a provider
        # reply recorded by an earlier test moves the estimate, and this
        # case depends on the estimate to decide whether folding happens.
        reset_token_ratio()
        self.addCleanup(reset_token_ratio)

    def test_oversized_history_is_compacted_before_the_first_model_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                template = local_chat.Chat(FakeAgent(), work, None)
                history = build_history()
                store.create_session("resume-long", template._session_metadata(), history)

                agent = FakeAgent()
                # The budget must sit below the history's own estimate: the
                # estimator reports tokens, not bytes, so a 20k budget no
                # longer fits this history and nothing would be folded.
                with mock.patch.dict(os.environ,
                                     {"CHAT_RESUME_MAX_INPUT_TOKENS": "12000"}):
                    chat = local_chat.Chat(agent, work, None, store=store,
                                           session_id="resume-long")
                    with redirect_stdout(io.StringIO()):
                        chat.run_turn("continue")

                self.assertTrue(agent.seen)
                first_request = json.loads(agent.seen[0])
                self.assertLessEqual(estimate_request_tokens(first_request, 0), 12000)
                self.assertEqual(first_request[0],
                                 {"role": "system", "content": SYSTEM_MARKER})
                self.assertEqual(first_request[1]["role"], "user")
                self.assertIn(TASK_MARKER, first_request[1]["content"])
                rendered = json.dumps(first_request, ensure_ascii=False)
                self.assertIn(FLAG_MARKER, rendered)
                self.assertIn("notes.md", rendered)
                self.assertIn(RECENT_MARKER, rendered)
                self.assertLess(len(first_request), len(history) + 1)

                persisted = store.load_messages("resume-long")
                self.assertEqual(persisted[0]["content"], SYSTEM_MARKER)
                self.assertEqual(persisted[1]["content"], TASK_MARKER)
                self.assertGreater(len(persisted), len(history))
            finally:
                store.close()

    def test_context_window_defaults_and_explicit_priority(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CHAMPION_CONTEXT_WINDOW_TOKENS", None)
                os.environ.pop("OI_CONTEXT_WINDOW_TOKENS", None)
                default = local_chat.Chat(FakeAgent(), work, None)
            with mock.patch.dict(os.environ,
                                 {"CHAMPION_CONTEXT_WINDOW_TOKENS": "8192"}):
                configured = local_chat.Chat(FakeAgent(), work, None)
                explicit = local_chat.Chat(FakeAgent(), work, None,
                                           context_window_tokens=4096)

        self.assertEqual(default.context_window_tokens, 262_144)
        self.assertEqual(configured.context_window_tokens, 8192)
        self.assertEqual(explicit.context_window_tokens, 4096)

    def test_history_within_budget_is_left_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                template = local_chat.Chat(FakeAgent(), work, None)
                history = [{"role": "system", "content": SYSTEM_MARKER},
                           {"role": "user", "content": TASK_MARKER},
                           {"role": "assistant", "content": "short reply"}]
                store.create_session("resume-short", template._session_metadata(), history)

                chat = local_chat.Chat(FakeAgent(), work, None, store=store,
                                       session_id="resume-short")

                self.assertEqual(chat.messages, history)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
