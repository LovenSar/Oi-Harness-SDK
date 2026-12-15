"""Browser resources are owned and released by their local chat session."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat

_agent_spec = importlib.util.spec_from_file_location(
    "local_chat_browser_workspace_agent", Path(__file__).resolve().parents[3] / "harness" / "src" / "adapters" / "ctf" / "champion_agent.py")
workspace_agent = importlib.util.module_from_spec(_agent_spec)
_agent_spec.loader.exec_module(workspace_agent)


def make_browser():
    driver = Mock()
    browser = Mock()
    page = Mock()
    driver.chromium.launch.return_value = browser
    browser.new_page.return_value = page
    page.goto.return_value = types.SimpleNamespace(status=200)
    page.url = "http://example.test"
    page.content.return_value = "<body>ok</body>"
    page.inner_text.return_value = ""
    playwright = Mock()
    playwright.start.return_value = driver
    return playwright, driver, browser, page


class LocalChatBrowserResourceTests(unittest.TestCase):
    def install_browsers(self, *browsers):
        api = types.ModuleType("playwright.sync_api")
        api.sync_playwright = Mock(side_effect=[item[0] for item in browsers])
        modules = {"playwright": types.ModuleType("playwright"),
                   "playwright.sync_api": api}
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        return api

    def test_chats_have_independent_browser_sessions_and_shutdown_releases_only_its_own(self):
        browser_a = make_browser()
        browser_b = make_browser()
        self.install_browsers(browser_a, browser_b)
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "a").mkdir()
            (work / "b").mkdir()
            chat_a = local_chat.Chat(workspace_agent, work / "a", None)
            chat_b = local_chat.Chat(workspace_agent, work / "b", None)

            out_a = chat_a.execute({"tool": "browser", "action": "navigate",
                                    "url": "http://a.test"})
            out_b = chat_b.execute({"tool": "browser", "action": "navigate",
                                    "url": "http://b.test"})

            self.assertIn("<body>ok</body>", out_a)
            self.assertIn("<body>ok</body>", out_b)
            browser_a[3].goto.assert_called_once_with(
                "http://a.test", timeout=20000, wait_until="domcontentloaded")
            browser_b[3].goto.assert_called_once_with(
                "http://b.test", timeout=20000, wait_until="domcontentloaded")
            self.assertIsNot(chat_a._browser_state, chat_b._browser_state)

            self.assertTrue(chat_a.shutdown())
            browser_a[2].close.assert_called_once()
            browser_a[1].stop.assert_called_once()
            browser_b[2].close.assert_not_called()
            browser_b[1].stop.assert_not_called()
            self.assertEqual(chat_b.execute({"tool": "browser", "action": "text"}), "")

            self.assertTrue(chat_b.shutdown())
            browser_b[2].close.assert_called_once()
            browser_b[1].stop.assert_called_once()

    def test_reset_releases_the_previous_session_browser(self):
        browser = make_browser()
        self.install_browsers(browser)
        with tempfile.TemporaryDirectory() as temp:
            chat = local_chat.Chat(workspace_agent, Path(temp), None)
            chat.execute({"tool": "browser", "action": "navigate",
                          "url": "http://example.test"})

            old_state = chat._browser_state
            chat.reset()

            browser[2].close.assert_called_once()
            browser[1].stop.assert_called_once()
            self.assertIsNot(chat._browser_state, old_state)
            self.assertEqual(chat._browser_state, {})
            chat.shutdown()


if __name__ == "__main__":
    unittest.main()
