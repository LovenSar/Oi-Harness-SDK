from __future__ import annotations

import json
import shutil
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness.tools.web_chat.server import ChatSession, serve
from harness.tools.web_chat.worktree import inspect_worktree


class _FakeModel:
    output_token_limit = 4096

    def complete(self, messages):
        raise AssertionError("the route test must not run the model")

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 1


class _FakeExecutor:
    def execute(self, call):
        return "ok"


def _git(cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *arguments], cwd=str(cwd), capture_output=True,
        check=True, text=True, timeout=10,
    )


class WorktreeInspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not installed")

    def test_temporary_directory_is_not_reported_as_git(self):
        with TemporaryDirectory() as raw:
            result = inspect_worktree(Path(raw))

        self.assertEqual(result, {
            "available": False,
            "mode": "directory",
            "branch": "",
            "head": "",
            "dirty": False,
        })
        self.assertNotIn("reason", result)
        self.assertNotIn(raw, json.dumps(result))

    def test_committed_repository_reports_head_and_tracked_dirty_state(self):
        with TemporaryDirectory() as raw:
            repo = Path(raw)
            _git(repo, "init")
            _git(repo, "config", "user.name", "Worktree Test")
            _git(repo, "config", "user.email", "worktree-test@example.invalid")
            (repo / "tracked.txt").write_text("initial\n", encoding="utf-8")
            _git(repo, "add", "tracked.txt")
            _git(repo, "commit", "-m", "initial")

            clean = inspect_worktree(repo)
            self.assertTrue(clean["available"])
            self.assertEqual(clean["mode"], "git")
            self.assertTrue(clean["branch"])
            self.assertRegex(clean["head"], r"^[0-9a-fA-F]{40}$")
            self.assertFalse(clean["dirty"])

            (repo / "untracked.txt").write_text("ignored by status\n", encoding="utf-8")
            self.assertFalse(inspect_worktree(repo)["dirty"])

            (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
            self.assertTrue(inspect_worktree(repo)["dirty"])

    def test_git_missing_and_timeout_are_unavailable(self):
        with TemporaryDirectory() as raw:
            repo = Path(raw)
            with patch(
                    "harness.tools.web_chat.worktree.subprocess.run",
                    side_effect=FileNotFoundError()):
                missing = inspect_worktree(repo)
            self.assertEqual(missing["mode"], "unavailable")
            self.assertFalse(missing["available"])
            self.assertEqual(missing["reason"], "git_not_found")
            self.assertNotIn(raw, json.dumps(missing))

            with patch(
                    "harness.tools.web_chat.worktree.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(["git"], 2.0)):
                timed_out = inspect_worktree(repo)
            self.assertEqual(timed_out["mode"], "unavailable")
            self.assertFalse(timed_out["available"])
            self.assertEqual(timed_out["reason"], "git_timeout")


class WorktreeRouteTests(unittest.TestCase):
    def test_session_mismatch_returns_409_with_active_session_id(self):
        with TemporaryDirectory() as raw:
            session = ChatSession(
                Path(raw), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, session_id="active-session")
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = (f"http://127.0.0.1:{server.server_address[1]}"
                   "/api/worktree?session_id=stale-session")
            try:
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(url, timeout=5).read()
                self.assertEqual(raised.exception.code, 409)
                try:
                    body = json.loads(raised.exception.read())
                finally:
                    raised.exception.close()
            finally:
                server.shutdown()
                server.server_close()
                session.close()

            self.assertEqual(body["code"], "session_mismatch")
            self.assertEqual(body["session_id"], "active-session")
            self.assertNotIn(str(Path(raw).resolve()), json.dumps(body))

    def test_success_response_adds_session_id_without_workspace_path(self):
        with TemporaryDirectory() as raw:
            session = ChatSession(
                Path(raw), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, session_id="active-session")
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = (f"http://127.0.0.1:{server.server_address[1]}"
                   "/api/worktree?session_id=active-session")
            try:
                response = urllib.request.urlopen(url, timeout=5)
                try:
                    body = json.loads(response.read())
                finally:
                    response.close()
            finally:
                server.shutdown()
                server.server_close()
                session.close()

            self.assertEqual(body["session_id"], "active-session")
            self.assertEqual(body["mode"], "directory")
            self.assertNotIn("workspace", body)
            self.assertNotIn(str(Path(raw).resolve()), json.dumps(body))


if __name__ == "__main__":
    unittest.main()
