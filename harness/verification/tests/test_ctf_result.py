"""Direct tests for CTF result, session identity and lease assembly."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from agent_runtime.contracts import SessionSpec
from agent_runtime.domains import ctf_result
from agent_runtime.domains.ctf_runtime import ctf_task_fingerprint


class CoreResultTests(unittest.TestCase):
    def test_core_result_keeps_schema_3_fields(self):
        result = ctf_result.core_result("done", 0.0, 120.0)
        self.assertEqual(result["stop_reason"], "done")
        self.assertEqual(result["schema_version"], 3)
        self.assertEqual(result["runtime"], "core")
        self.assertEqual(result["solved"], [])
        self.assertEqual(result["pending_reconciliation"], [])
        self.assertIsNone(result["input_tokens"])
        self.assertIn("elapsed_seconds", result)

    def test_task_status_maps_terminal_and_failure_reasons(self):
        self.assertEqual(ctf_result.task_status("done"), "completed")
        self.assertEqual(ctf_result.task_status("cancelled"), "cancelled")
        self.assertEqual(ctf_result.task_status("waiting_approval"), "waiting_approval")
        self.assertEqual(ctf_result.task_status("needs_reconciliation"), "needs_reconciliation")
        self.assertEqual(ctf_result.task_status("llm_error"), "failed")
        self.assertEqual(ctf_result.task_status("runtime_journal_busy"), "failed")
        self.assertEqual(ctf_result.task_status("max_turns"), "running")

    def test_endpoint_identity_strips_credentials_and_slash(self):
        self.assertEqual(
            ctf_result.endpoint_identity("http://user:secret@db.host:8080/a/"),
            "http://db.host:8080/a")


class SessionMetadataTests(unittest.TestCase):
    def _metadata(self, task, environ, tool_specs=None):
        with tempfile.TemporaryDirectory() as temporary:
            return ctf_result.build_session_metadata(
                task,
                tool_specs=tool_specs or {},
                llm_max_tokens=65536,
                llm_retries=3,
                llm_timeout=240,
                context_window_tokens=3072,
                workspace=Path(temporary),
                session_spec_cls=SessionSpec,
                task_fingerprint=ctf_task_fingerprint,
                environ=environ,
            )

    def test_identity_uses_explicit_inputs_not_globals(self):
        task = {"challenge": {"id": "C1"}, "target_instance": "inst-1"}
        environ = {"LLM_MODEL": "fixture-model", "LLM_BASE_URL": "https://model.invalid/v1"}
        specs = {"submit_flag": SimpleNamespace(capabilities=("submit",))}
        metadata = self._metadata(task, environ, specs)
        spec = SessionSpec.from_dict(metadata)
        self.assertEqual(spec.domain, "ctf")
        self.assertEqual(spec.model_config_id, "openai-compatible:fixture-model")
        self.assertEqual(metadata["challenge_id"], "C1")
        self.assertEqual(metadata["target_instance"], "inst-1")
        self.assertEqual(metadata["tool_names"], ["submit_flag"])
        self.assertEqual(spec.capabilities, ("submit",))
        self.assertEqual(spec.context_window_tokens, 3072)

    def test_metadata_does_not_embed_secrets(self):
        task = {"challenge": {"id": "C1"}}
        environ = {"LLM_API_KEY": "secret-one", "LLM_MODEL": "m"}
        metadata = self._metadata(task, environ)
        self.assertNotIn("secret", json.dumps(metadata))

    def test_gateway_requires_execution_id(self):
        task = {"challenge": {"id": "C1"}}
        with self.assertRaisesRegex(ValueError, "execution ID"):
            self._metadata(task, {"CORTEX_AGENT_TOKEN": "tok", "CHAMPION_EXECUTION_ID": ""})

    def test_rotating_key_does_not_change_fingerprint(self):
        task = {"challenge": {"id": "C1"}}
        base = self._metadata(task, {"LLM_API_KEY": "secret-one", "LLM_MODEL": "m"})
        rotated = self._metadata(task, {"LLM_API_KEY": "secret-two", "LLM_MODEL": "m"})
        self.assertEqual(base["model_config_fingerprint"],
                         rotated["model_config_fingerprint"])


class LeaseAssemblyTests(unittest.TestCase):
    def test_acquire_returns_lease_when_ready(self):
        lease = Mock()
        lease_cls = Mock(acquire=Mock(return_value=lease))
        with tempfile.TemporaryDirectory() as temporary:
            result_lease, failure = ctf_result.acquire_workspace_lease(
                Path(temporary), 0.0,
                lease_cls=lease_cls, log=Mock(), runtime_mode="core")
        self.assertIs(result_lease, lease)
        self.assertIsNone(failure)

    def test_busy_lease_returns_lock_result(self):
        lease_cls = Mock(acquire=Mock(return_value=None))
        with tempfile.TemporaryDirectory() as temporary:
            _, failure = ctf_result.acquire_workspace_lease(
                Path(temporary), 0.0,
                lease_cls=lease_cls, log=Mock(), runtime_mode="v1")
        self.assertEqual(failure["stop_reason"], "runtime_journal_busy")
        # v1 是历史标签，结果归一到 core。
        self.assertEqual(failure["runtime"], "core")

    def test_oserror_returns_journal_error_result(self):
        lease_cls = Mock(acquire=Mock(side_effect=OSError("locked")))
        with tempfile.TemporaryDirectory() as temporary:
            _, failure = ctf_result.acquire_workspace_lease(
                Path(temporary), 0.0,
                lease_cls=lease_cls, log=Mock(), runtime_mode="core")
        self.assertEqual(failure["stop_reason"], "runtime_journal_error")

    def test_missing_lease_class_returns_none(self):
        self.assertIsNone(
            ctf_result.acquire_workspace_lease(
                "work", 0.0, lease_cls=None, log=Mock(), runtime_mode="core")[1])


if __name__ == "__main__":
    unittest.main()
