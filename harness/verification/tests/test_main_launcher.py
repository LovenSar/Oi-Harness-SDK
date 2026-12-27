"""Launcher atoms: pid liveness, port probe, lock lifecycle."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness.tools import cli as launcher

ROOT = Path(__file__).resolve().parents[3]


class PidAndPortTests(unittest.TestCase):
    def test_current_pid_is_running(self):
        self.assertTrue(launcher.pid_running(os.getpid()))

    def test_zero_and_negative_pids_are_not_running(self):
        self.assertFalse(launcher.pid_running(0))
        self.assertFalse(launcher.pid_running(-1))

    def test_port_free_matches_a_bound_socket(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
            holder.bind(("127.0.0.1", 0))
            port = holder.getsockname()[1]
            self.assertFalse(launcher.port_free("127.0.0.1", port))
        self.assertTrue(launcher.port_free("127.0.0.1", port))


class LockTests(unittest.TestCase):
    def test_lock_round_trip_in_a_temporary_root(self):
        with TemporaryDirectory() as tmp:
            original = launcher.ROOT
            launcher.ROOT = Path(tmp)
            try:
                launcher.write_lock(8767)
                self.assertEqual(launcher.read_lock(8767), os.getpid())
                launcher.release_lock(8767)
                self.assertIsNone(launcher.read_lock(8767))
            finally:
                launcher.ROOT = original

    def test_force_release_removes_a_foreign_lock(self):
        with TemporaryDirectory() as tmp:
            original = launcher.ROOT
            launcher.ROOT = Path(tmp)
            try:
                path = launcher.lock_path(8767)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("999999", encoding="utf-8")
                # Not our pid, so a normal release must keep it.
                launcher.release_lock(8767)
                self.assertTrue(path.exists())
                launcher.release_lock(8767, force=True)
                self.assertFalse(path.exists())
            finally:
                launcher.ROOT = original

    def test_read_lock_tolerates_garbage(self):
        with TemporaryDirectory() as tmp:
            original = launcher.ROOT
            launcher.ROOT = Path(tmp)
            try:
                path = launcher.lock_path(8767)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("not-a-pid", encoding="utf-8")
                self.assertIsNone(launcher.read_lock(8767))
            finally:
                launcher.ROOT = original


class DependencyCheckTests(unittest.TestCase):
    def test_local_env_loader_only_accepts_model_configuration(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text(
                "LLM_MODEL=deepseek-v4.1-flash\n"
                "LLM_API_KEY=unit-test-key\n"
                "SVIP_BASE_URL=https://svip.example/v1\n"
                "SVIP_API_KEY=svip-placeholder-key\n"
                "SVIP_MODEL_NAME=from-dotenv-model\n"
                "CTFY_TOKEN=must-not-be-loaded\n"
                "SVIP_UNALLOWED=must-not-be-loaded\n"
                "UNRELATED_SETTING=must-not-be-loaded\n",
                encoding="utf-8",
            )
            original = launcher.ROOT
            launcher.ROOT = root
            try:
                with patch.dict(os.environ,
                                {"SVIP_MODEL_NAME": "preexisting-model"},
                                clear=True):
                    launcher._load_local_env()
                    self.assertEqual(
                        os.environ.get("LLM_MODEL"), "deepseek-v4.1-flash")
                    self.assertEqual(
                        os.environ.get("LLM_API_KEY"), "unit-test-key")
                    self.assertEqual(
                        os.environ.get("SVIP_BASE_URL"),
                        "https://svip.example/v1")
                    self.assertEqual(
                        os.environ.get("SVIP_API_KEY"),
                        "svip-placeholder-key")
                    self.assertEqual(
                        os.environ.get("SVIP_MODEL_NAME"), "preexisting-model")
                    self.assertNotIn("CTFY_TOKEN", os.environ)
                    self.assertNotIn("SVIP_UNALLOWED", os.environ)
                    self.assertNotIn("UNRELATED_SETTING", os.environ)
            finally:
                launcher.ROOT = original

    def test_checks_cover_python_modules_and_port(self):
        with TemporaryDirectory() as tmp:
            checks = launcher.check_dependencies(
                host="127.0.0.1", port=0, base_url="http://127.0.0.1:1/v1",
                workspace=Path(tmp), verbose=False)
        messages = [message for _, message in checks]
        self.assertTrue(any("Python" in message for message in messages))
        self.assertTrue(any("oi_core" in message for message in messages))
        self.assertTrue(any("gateway" in message for message in messages))
        self.assertTrue(any("workspace writable" in message for message in messages))

    def test_gateway_failure_is_a_warning_not_a_blocker(self):
        with TemporaryDirectory() as tmp:
            checks = launcher.check_dependencies(
                host="127.0.0.1", port=0, base_url="http://127.0.0.1:1/v1",
                workspace=Path(tmp), verbose=False)
        blocker = [(ok, message) for ok, message in checks
                   if not ok and "gateway" not in message]
        self.assertEqual(blocker, [])


class RootEntryTests(unittest.TestCase):
    """``python main.py`` must delegate to the existing launcher."""

    def _run(self, *args: str, cwd: Path | None = None):
        return subprocess.run(
            [sys.executable, str(ROOT / "main.py"), *args],
            cwd=str(cwd or ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)

    def test_help_is_forwarded(self):
        finished = self._run("--help")
        self.assertEqual(finished.returncode, 0)
        self.assertIn("Launch the Oi web console", finished.stdout)

    def test_status_forwards_port_and_exit_code(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        finished = self._run("--status", "--port", str(port))
        self.assertEqual(finished.returncode, 1)
        self.assertIn(f"port {port}: not running", finished.stdout)

    def test_launches_from_another_working_directory(self):
        with TemporaryDirectory() as tmp:
            finished = self._run("--help", cwd=Path(tmp))
        self.assertEqual(finished.returncode, 0)
        self.assertIn("Launch the Oi web console", finished.stdout)


if __name__ == "__main__":
    unittest.main()
