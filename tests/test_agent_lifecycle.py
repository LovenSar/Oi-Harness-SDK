"""Malformed model outputs must not abort a job or leak browser resources."""
import json
import hashlib
import os
import re
import sys
import unittest
from types import ModuleType
from unittest.mock import Mock, patch

from test_champion_agent import setup_env, agent


class AgentLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = setup_env(self)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.restore_paths)
        self.addCleanup(agent.close_browser)

    def restore_paths(self):
        agent.WORK_DIR = self.old_work
        agent.RESULT_PATH = self.old_work / "result.json"
        agent.BLACKBOARD = self.old_work / "blackboard.json"
        agent._tool_history.clear()

    def test_malformed_model_arguments_are_rejected_by_validation(self):
        # 畸形参数在注册表校验层被拒绝并返回 Error 文本；core 循环收到 Error
        # 结果后继续推进，不执行副作用。继续运行的行为由 adapter 闭环用例覆盖。
        malformed = [
            {"tool": "bash", "command": None},
            {"tool": "bash", "command": "unused", "timeout": True},
            {"tool": "bash", "command": "unused", "timeout": 10 ** 1000},
            {"tool": "submit_flag", "flag": "bad", "question_id": {}},
            {"tool": "browser", "action": ["navigate"]},
            {"tool": "write_file", "path": "a.txt", "content": None},
        ]
        for call in malformed:
            with self.subTest(call=call):
                error = agent.registry_validate(call)
                self.assertIsNotNone(error)
                self.assertTrue(error.startswith("Error:"))
        well_formed = {"tool": "read_file", "path": "attachments/flag.txt"}
        self.assertIsNone(agent.registry_validate(well_formed))

    def test_special_file_io_is_refused(self):
        read_error = agent.read_file(os.devnull)
        write_error = agent.write_file(os.devnull, "unused")
        self.assertTrue("regular file" in read_error or "outside the workspace" in read_error)
        self.assertTrue("regular file" in write_error or "outside the workspace" in write_error)

    def test_file_tools_reject_absolute_paths_outside_the_workspace(self):
        work = self.root / "workspace"
        work.mkdir()
        outside = self.root / "private.txt"
        outside.write_text("keep me", encoding="utf-8")
        link = work / "private-link.txt"
        original_work = agent.WORK_DIR
        agent.WORK_DIR = work
        try:
            read_error = agent.read_file(str(outside))
            legacy_write_error = agent.write_file(str(outside), "overwrite")
            versioned_write_error = agent.write_file(
                str(outside), "overwrite", expected_sha256="missing")
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                link_read_error = None
            else:
                link_read_error = agent.read_file(str(link))
        finally:
            agent.WORK_DIR = original_work

        errors = [read_error, legacy_write_error, versioned_write_error]
        if link_read_error is not None:
            errors.append(link_read_error)
        for error in errors:
            self.assertIn("outside the workspace", error)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep me")

    def test_rewriting_file_truncates_existing_content(self):
        path = agent.WORK_DIR / "output.txt"
        path.write_text("previous long content")
        self.assertIn("Written", agent.write_file("output.txt", "short"))
        self.assertEqual(path.read_text(), "short")

    def test_write_file_uses_lf_for_linux_scripts(self):
        agent.write_file("solve.sh", "#!/bin/sh\r\necho hi\r\n")
        data = (agent.WORK_DIR / "solve.sh").read_bytes()
        self.assertEqual(data, b"#!/bin/sh\necho hi\n")

    def test_write_file_uses_crlf_for_windows_scripts(self):
        agent.write_file("run.bat", "@echo off\necho hi\n")
        data = (agent.WORK_DIR / "run.bat").read_bytes()
        self.assertIn(b"\r\n", data)
        self.assertNotIn(b"\n\n", data.replace(b"\r\n", b""))

    def test_read_file_decodes_gbk_attachment(self):
        path = agent.WORK_DIR / "gbk.txt"
        path.write_bytes("中文内容".encode("gbk"))
        observed = agent.read_file("gbk.txt")
        self.assertIn("中文内容", observed)
        self.assertNotIn("�", observed)

    def test_normalize_shell_command_strips_crlf_and_maps_workdir(self):
        normalized = agent._normalize_shell_command(
            "cd /ctfy/work && printf 'ok'\r\n", agent.WORK_DIR)
        self.assertNotIn("\r", normalized)
        self.assertNotIn("/ctfy/work", normalized)
        self.assertIn("printf 'ok'", normalized)

    def test_bash_batch_aggregates_parallel_output_and_keeps_an_artifact(self):
        result = agent.run_bash_batch([
            {"command": "printf 'alpha'", "label": "one"},
            {"command": "printf 'beta'", "label": "two"},
        ])
        self.assertIn("=== [one]", result)
        self.assertIn("=== [two]", result)
        self.assertIn("alpha", result)
        self.assertIn("beta", result)
        artifacts = list((agent.WORK_DIR / "artifacts").glob("bash_batch_*.log"))
        self.assertEqual(len(artifacts), 1)
        self.assertIn("alpha", artifacts[0].read_text(encoding="utf-8"))

    def test_read_files_aggregates_multiple_paths(self):
        agent.write_file("one.txt", "first")
        agent.write_file("two.txt", "second")
        result = agent.read_files(["one.txt", "two.txt"])
        self.assertIn("=== [file 1] one.txt", result)
        self.assertIn("=== [file 2] two.txt", result)
        self.assertIn("first", result)
        self.assertIn("second", result)

    def test_batch_tool_validation_accepts_only_well_formed_inputs(self):
        self.assertIsNone(agent.tool_call_error({
            "tool": "bash_batch",
            "commands": [{"command": "id", "label": "one"}],
        }))
        self.assertIn("non-empty", agent.tool_call_error({
            "tool": "bash_batch", "commands": []}))
        self.assertIn("at most 8", agent.tool_call_error({
            "tool": "bash_batch",
            "commands": ["id"] * 9}))
        self.assertIsNone(agent.tool_call_error({
            "tool": "read_files", "paths": ["a.txt", "b.txt"]}))
        self.assertIn("non-empty", agent.tool_call_error({
            "tool": "read_files", "paths": []}))

    def test_worker_mode_blocks_workspace_escape(self):
        with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}):
            for command in ("cd .. && ls", "cd ../../ && ls",
                            "cd /tmp && ls", "cat ../../AGENTS.md"):
                with self.subTest(command=command):
                    result = agent.run_bash(command)
                    self.assertIn("restricted", result)
            allowed = agent.run_bash("cd attachments && ls")
            self.assertNotIn("restricted", allowed)

    def test_worker_mode_uses_runtime_task_and_redirects_submit(self):
        old = os.environ.get("CTFY_WORKER_MODE")
        os.environ["CTFY_WORKER_MODE"] = "1"
        agent.set_runtime_task({
            "challenge": {"name": "runtime task"},
            "questions": [{"id": "flag", "prompt": "submit"}],
        })
        try:
            self.assertEqual(agent.read_task()["questions"][0]["id"], "flag")
            redirect = agent.submit_flag("flag{a1b2c3d4e5f6}", "flag")
            self.assertIn("disabled", redirect)
            self.assertIn("record_answer", redirect)
            self.assertIn("disabled", agent.mcp_call("get_instance"))
        finally:
            agent.set_runtime_task(None)
            if old is None:
                os.environ.pop("CTFY_WORKER_MODE", None)
            else:
                os.environ["CTFY_WORKER_MODE"] = old

    def test_versioned_file_write_rejects_a_stale_hash(self):
        path = agent.WORK_DIR / "versioned.txt"
        agent.write_file("versioned.txt", "first", expected_sha256="missing")
        observed = agent.read_file("versioned.txt", include_version=True)
        match = re.search(r"\[file-version sha256=([0-9a-f]{64})\]", observed)
        self.assertIsNotNone(match)
        version = match.group(1)

        self.assertIn("Written", agent.write_file(
            "versioned.txt", "second", expected_sha256=version))
        stale = agent.write_file("versioned.txt", "stale", expected_sha256=version)

        self.assertIn("file changed since it was read", stale)
        self.assertEqual(path.read_text(encoding="utf-8"), "second")
        self.assertEqual(version, hashlib.sha256(b"first").hexdigest())

    def test_ctf_tool_contract_requires_and_exposes_file_versions(self):
        path = agent.WORK_DIR / "ctf-read.txt"
        path.write_text("challenge notes", encoding="utf-8")

        error = agent.tool_call_error({
            "tool": "write_file", "path": "ctf-read.txt", "content": "new notes"})
        observed = agent.read_file("ctf-read.txt", include_version=True)

        self.assertIn("expected_sha256", error)
        self.assertRegex(observed,
                         r"^\[file-version sha256=[0-9a-f]{64}\]\nchallenge notes$")

    def test_corrupt_or_large_state_is_not_loaded(self):
        for text in ("[]", '{"data":"' + "x" * (2 * 1024 * 1024) + '"}'):
            with self.subTest(size=len(text)):
                (agent.WORK_DIR / "task.json").write_text(text)
                (agent.WORK_DIR / "context_seed.json").write_text(text)
                self.assertEqual(agent.read_task(), {})
                self.assertEqual(agent.load_seed(), {})

    def test_browser_initialization_failure_stops_driver_and_browser(self):
        api = ModuleType("playwright.sync_api")
        driver = Mock()
        chrome = driver.chromium.launch.return_value
        chrome.new_page.side_effect = RuntimeError("browser crashed")
        api.sync_playwright = Mock()
        api.sync_playwright.return_value.start.return_value = driver
        with patch.dict(sys.modules, {"playwright": ModuleType("playwright"), "playwright.sync_api": api}):
            self.assertIn("unavailable", agent.browser("navigate", url="http://example.test"))
            self.assertIn("unavailable", agent.browser("navigate", url="http://example.test"))
        chrome.close.assert_called_once()
        driver.stop.assert_called_once()
        api.sync_playwright.assert_called_once()

    def test_agent_exception_still_closes_browser(self):
        driver, chrome = Mock(), Mock()
        with patch.object(agent, "DRY_RUN", False), patch.object(agent, "start_oob"), \
                patch.object(agent, "_oob_proc", None), \
                patch.object(agent, "run_agent", side_effect=RuntimeError("failed")):
            agent._pw_state = {"browser": chrome, "pw": driver}
            with self.assertRaisesRegex(RuntimeError, "failed"):
                agent.main()
        chrome.close.assert_called_once()
        driver.stop.assert_called_once()

    def test_main_holds_workspace_lease_before_task_load_and_through_run(self):
        task = agent.read_task()

        def assert_lease_held():
            self.assertIsNone(agent.CTFWorkspaceLease.acquire(agent.WORK_DIR / "runtime.sqlite3"))

        def read_task():
            assert_lease_held()
            return task

        def run_agent(_task, cancel_event=None, *, workspace_lease=None):
            self.assertIsNotNone(workspace_lease)
            assert_lease_held()
            return {"schema_version": 3, "stop_reason": "done"}

        with patch.object(agent, "DRY_RUN", False), \
                patch.object(agent, "read_task", side_effect=read_task), \
                patch.object(agent, "enrich_task", side_effect=lambda value: value), \
                patch.object(agent, "log_kb_status"), patch.object(agent, "start_oob"), \
                patch.object(agent, "_oob_proc", None), \
                patch.object(agent, "run_agent", side_effect=run_agent), \
                patch.object(agent, "close_browser"):
            self.assertEqual(agent.main(), 0)

        released = agent.CTFWorkspaceLease.acquire(agent.WORK_DIR / "runtime.sqlite3")
        self.assertIsNotNone(released)
        released.close()
        self.assertEqual(json.loads(agent.RESULT_PATH.read_text())['stop_reason'], "done")

    def test_main_does_not_overwrite_result_when_workspace_is_busy(self):
        result_path = agent.RESULT_PATH
        result_path.write_text('{"stop_reason":"owned"}', encoding="utf-8")
        lease = agent.CTFWorkspaceLease.acquire(agent.WORK_DIR / "runtime.sqlite3")
        self.assertIsNotNone(lease)
        try:
            for dry_run in (False, True):
                result_path.write_text('{"stop_reason":"owned"}', encoding="utf-8")
                with patch.object(agent, "DRY_RUN", dry_run), \
                        patch.object(agent, "read_task") as read_task:
                    self.assertEqual(agent.main(), 1)
                read_task.assert_not_called()
                self.assertEqual(result_path.read_text(encoding="utf-8"),
                                 '{"stop_reason":"owned"}')
        finally:
            lease.close()


if __name__ == "__main__":
    unittest.main()
