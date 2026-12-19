"""File write preconditions protect workspace edits from stale sessions."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from oi_core.file_versions import FileVersionError, FileVersionManager


class FileVersionManagerTests(unittest.TestCase):
    def test_new_file_requires_missing_precondition_and_returns_its_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = FileVersionManager(root, root / "locks")

            with self.assertRaisesRegex(FileVersionError, "expected_sha256 is required"):
                manager.write("new.txt", "first", expected_sha256=None)
            result = manager.write("new.txt", "first", expected_sha256="missing")

            expected = hashlib.sha256(b"first").hexdigest()
            self.assertEqual((root / "new.txt").read_text(encoding="utf-8"), "first")
            self.assertIn(f"[file-version sha256={expected}]", result)

    def test_existing_file_requires_exact_version_and_conflict_keeps_contents(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "existing.txt"
            target.write_text("original", encoding="utf-8")
            manager = FileVersionManager(root, root / "locks")
            version = hashlib.sha256(b"original").hexdigest()

            with self.assertRaisesRegex(FileVersionError, "expected it to be missing") as error:
                manager.write("existing.txt", "unsafe", expected_sha256="missing")
            self.assertFalse(error.exception.side_effect_unknown)
            self.assertEqual(target.read_text(encoding="utf-8"), "original")

            target.write_text("external update", encoding="utf-8")
            with self.assertRaisesRegex(FileVersionError, "file changed since it was read"):
                manager.write("existing.txt", "stale", expected_sha256=version)
            self.assertEqual(target.read_text(encoding="utf-8"), "external update")

    def test_write_rejects_paths_outside_the_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "workspace"
            root.mkdir()
            outside = Path(temp) / "outside.txt"
            outside.write_text("keep me", encoding="utf-8")
            manager = FileVersionManager(root, root / "locks")

            for path in ("../outside.txt", outside):
                with self.subTest(path=path), self.assertRaisesRegex(
                        FileVersionError, "outside the workspace"):
                    manager.write(path, "overwrite", expected_sha256="missing")

            self.assertEqual(outside.read_text(encoding="utf-8"), "keep me")

    def test_write_rejects_symlink_targets_outside_the_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "workspace"
            root.mkdir()
            outside = Path(temp) / "outside.txt"
            outside.write_text("keep me", encoding="utf-8")
            link = root / "linked.txt"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("symbolic links are unavailable in this environment")
            manager = FileVersionManager(root, root / "locks")

            with self.assertRaisesRegex(FileVersionError, "outside the workspace"):
                manager.write("linked.txt", "overwrite", expected_sha256="missing")

            self.assertEqual(outside.read_text(encoding="utf-8"), "keep me")

    def test_replace_failure_is_reported_as_an_unknown_side_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = FileVersionManager(root, root / "locks")
            with patch.object(manager, "_atomic_replace", side_effect=OSError("disk error")):
                with self.assertRaisesRegex(FileVersionError,
                                            "atomic file replacement failed") as error:
                    manager.write("new.txt", "content", expected_sha256="missing")

            self.assertTrue(error.exception.side_effect_unknown)

    def test_parallel_sessions_cannot_both_commit_from_the_same_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "shared.txt"
            target.write_text("base", encoding="utf-8")
            version = hashlib.sha256(b"base").hexdigest()
            barrier = threading.Barrier(3)
            results: list[str] = []
            failures: list[str] = []

            def update(content: str):
                manager = FileVersionManager(root, root / "locks")
                barrier.wait()
                try:
                    results.append(manager.write("shared.txt", content,
                                                 expected_sha256=version))
                except FileVersionError as exc:
                    failures.append(str(exc))

            threads = [threading.Thread(target=update, args=(value,))
                       for value in ("session-a", "session-b")]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=5)

            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(len(results), 1)
            self.assertEqual(len(failures), 1)
            self.assertIn(target.read_text(encoding="utf-8"), {"session-a", "session-b"})

    def test_file_lock_is_shared_with_another_process(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "shared.txt"
            target.write_text("base", encoding="utf-8")
            manager = FileVersionManager(root, root / "locks")
            version = hashlib.sha256(b"base").hexdigest()
            script = (
                "from oi_core.file_versions import FileVersionManager; import sys; "
                "print('ready', flush=True); "
                "print(FileVersionManager(sys.argv[1], sys.argv[2]).write("
                "'shared.txt', 'child', expected_sha256=sys.argv[3]))"
            )
            repo_root = Path(__file__).resolve().parents[3]
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (
                str(repo_root / "harness" / "src"), env.get("PYTHONPATH", ""))))
            with manager._exclusive_lock(manager._target("shared.txt")):
                process = subprocess.Popen(
                    [sys.executable, "-c", script, str(root), str(root / "locks"), version],
                    cwd=repo_root, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                ready = process.stdout.readline().strip()
                time.sleep(0.2)
                blocked = process.poll() is None
            stdout, stderr = process.communicate(timeout=5)

            self.assertEqual(ready, "ready")
            self.assertTrue(blocked, "other process bypassed the file lock")
            self.assertEqual(process.returncode, 0, stderr)
            self.assertIn("file-version sha256=", stdout)
            self.assertEqual(target.read_text(encoding="utf-8"), "child")

    def test_version_marker_is_small_enough_to_survive_tool_output_clipping(self):
        from harness.tools.local_chat_tools import _clip_output

        body = "x" * 5000
        version = hashlib.sha256(body.encode("utf-8")).hexdigest()
        output = _clip_output(body + f"\n[file-version sha256={version}]", 4000,
                              preserve_file_version=True)

        self.assertLessEqual(len(output), 4000)
        self.assertRegex(output, re.escape(f"[file-version sha256={version}]") + r"$")


if __name__ == "__main__":
    unittest.main()
