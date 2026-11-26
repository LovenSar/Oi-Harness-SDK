from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import main


class MainEntryTests(unittest.TestCase):
    def test_bare_ctf_profile_fills_speed_defaults_without_replacing_env(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            env = {"LLM_MODEL": "kept-model", "CTFY_KB_DIR": "knowledge"}
            env_file = root / "missing.env"

            work = main.apply_ctf_defaults(env, root, env_file)

            self.assertEqual(env["LLM_MODEL"], "kept-model")
            self.assertEqual(env["CHAMPION_RUNTIME"], "core")
            self.assertEqual(env["LLM_REASONING_EFFORT"], "max")
            self.assertEqual(env["CHAMPION_CONTEXT_WINDOW_TOKENS"], "auto")
            self.assertEqual(work, root / "work")
            self.assertEqual(env["CTFY_KB_DIR"], str((root / "knowledge").resolve()))

    def test_explicit_work_dir_stays(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            explicit = (Path(temporary) / "challenges" / "one").resolve()
            env = {"CTFY_WORK_DIR": str(explicit)}

            work = main.apply_ctf_defaults(env, root, root / "missing.env")

            self.assertEqual(work, explicit)

    @unittest.skipUnless(os.name == "nt", "Windows drive paths")
    def test_a_windows_drive_root_stays_absolute(self):
        root = Path("E:/agent-root")
        env = {}

        work = main.apply_ctf_defaults(env, root, Path("missing.env"))

        self.assertEqual(work, root / "work")

    def test_bare_entry_starts_the_web_chat(self):
        fake = types.ModuleType("local_chat_cli")
        fake.main = mock.Mock(return_value=0)
        original = sys.argv
        try:
            with mock.patch.dict(sys.modules, {"local_chat_cli": fake}):
                self.assertEqual(main.main([]), 0)
                self.assertEqual(sys.argv, ["main.py", "--web"])
        finally:
            sys.argv = original
        fake.main.assert_called_once_with()

    def test_ctf_subcommand_keeps_the_core_entry(self):
        with mock.patch.object(main, "_start_ctf", return_value=0) as start:
            self.assertEqual(main.main(["ctf"]), 0)

        start.assert_called_once_with()

    def test_run_subcommand_dispatches_to_the_shared_chat_entry(self):
        fake = types.ModuleType("local_chat_cli")
        fake.main = mock.Mock(return_value=0)
        original = sys.argv
        try:
            with mock.patch.dict(sys.modules, {"local_chat_cli": fake}):
                self.assertEqual(main.main([
                    "run", "--prompt-file", "task.md", "--domain", "programming",
                ]), 0)
                self.assertEqual(sys.argv, [
                    "main.py", "--prompt-file", "task.md", "--domain", "programming",
                ])
        finally:
            sys.argv = original
        fake.main.assert_called_once_with()

    def test_run_subcommand_requires_a_prompt_file(self):
        fake = types.ModuleType("local_chat_cli")
        fake.main = mock.Mock(return_value=0)
        with mock.patch.dict(sys.modules, {"local_chat_cli": fake}):
            self.assertEqual(main.main(["run", "--domain", "programming"]), 2)
        fake.main.assert_not_called()

    def test_ctf_subcommand_does_not_reinterpret_prompt_options(self):
        fake = types.ModuleType("local_chat_cli")
        fake.main = mock.Mock(return_value=0)
        with mock.patch.dict(sys.modules, {"local_chat_cli": fake}):
            self.assertEqual(main.main(["ctf", "--prompt-file", "task.md"]), 2)
        fake.main.assert_not_called()

    def test_root_prompt_options_route_to_the_shared_chat_entry(self):
        fake = types.ModuleType("local_chat_cli")
        fake.main = mock.Mock(return_value=0)
        original = sys.argv
        try:
            with mock.patch.dict(sys.modules, {"local_chat_cli": fake}):
                self.assertEqual(main.main([
                    "--domain", "programming", "--prompt-file", "task.md",
                ]), 0)
                self.assertEqual(sys.argv, [
                    "main.py", "--domain", "programming", "--prompt-file", "task.md",
                ])
        finally:
            sys.argv = original
        fake.main.assert_called_once_with()

    def test_prompt_file_path_is_a_root_entry_shorthand(self):
        fake = types.ModuleType("local_chat_cli")
        fake.main = mock.Mock(return_value=0)
        original = sys.argv
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_text("inspect this workspace", encoding="utf-8")
            try:
                with mock.patch.dict(sys.modules, {"local_chat_cli": fake}):
                    self.assertEqual(main.main([
                        str(prompt), "--domain", "programming",
                    ]), 0)
                    self.assertEqual(sys.argv, [
                        "main.py", "--prompt-file", str(prompt),
                        "--domain", "programming",
                    ])
            finally:
                sys.argv = original
        fake.main.assert_called_once_with()

    def test_absolute_prompt_path_alone_is_a_root_entry_shorthand(self):
        fake = types.ModuleType("local_chat_cli")
        fake.main = mock.Mock(return_value=0)
        original = sys.argv
        with tempfile.TemporaryDirectory() as temporary:
            prompt = (Path(temporary) / "task.md").resolve()
            prompt.write_text("inspect this workspace", encoding="utf-8")
            try:
                with mock.patch.dict(sys.modules, {"local_chat_cli": fake}):
                    self.assertEqual(main.main([str(prompt)]), 0)
                    self.assertEqual(sys.argv, [
                        "main.py", "--prompt-file", str(prompt),
                    ])
            finally:
                sys.argv = original
        fake.main.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
