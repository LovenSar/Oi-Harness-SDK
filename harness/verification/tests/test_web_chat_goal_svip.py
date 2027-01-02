"""Focused contract tests for the Goal web API and SVIP configuration."""
from __future__ import annotations

import json
import multiprocessing
import hashlib
import math
import os
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from copy import copy, deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import (
    ModelResponse, PromptProfile, RunResult, RunStatus, RuntimeEvent, ToolCall,
    ToolResult,
)
from oi_core.context_handoff import ContextHandoff, ContextHandoffError
from oi_core.engineer_envelope import (
    BinaryGrade, BinaryRubric, BinaryScore, EngineerBudgetContract,
    EngineerReceipt, EngineerTaskEnvelope,
    engineer_subagent_request, _rubric_hash,
)
from oi_core.errors import ModelRequestError, ModelResponseErrorKind
from oi_core.goal import GoalContractBundle, GoalContractBundleSet, GoalState
from oi_core.handoff_confirmation import HandoffConfirmation
from oi_core.intent_contract import IntentSlice
from oi_core.tasks.process_worker_api import from_wire, to_wire

from harness.tools.web_chat.providers import ProviderStore, resolve_svip_config
from harness.tools.subagent_process_broker import ParentSubagentBroker
from harness.tools.web_chat.goal_bridge import (
    WebGoalTaskAdapter, _evaluate_multi_bundle_completion,
)
from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.web_chat.process_subagent import (
    _EngineerTerminalMarkerRuntime,
)
from harness.tools.web_chat.prompt_profiles import (
    PromptProfileModelMismatchError,
    PromptProfileResolverMissingError,
    PromptProfileRegistry,
    PromptProfileTaskTypeError,
    PromptTemplateHashMismatchError,
    get_builtin_prompt_profile,
    get_builtin_prompt_profile_registry,
    sha256_utf8,
)
from harness.tools.web_chat.server import (
    ENGINEER_BATCH_RECOVERY_REQUIRED, GOAL_EVENT_KINDS, ChatSession, EventHub,
    WEB_TOOL_SPECS, serve,
)
from harness.tools.web_chat.sessions import SessionManager
from harness.tools.web_chat.verifier_registry import (
    VerifierDescriptor, VerifierFactoryRegistry, VerifierRegistry,
)


def _cross_process_multi_parent_verifier(projection):
    refs = tuple(sorted({
        ref
        for batch in projection.get("batches", ())
        for child in batch.get("children", ())
        for ref in child.get("evidence_refs", ())
        if isinstance(ref, str)
    }))
    return {
        "verified": "verifier:cross-process-sibling" in refs,
        "evidence_refs": list(refs),
    }


def _cross_process_multi_recover_worker(
        journal_root: str, session_id: str, descriptor_payload: dict,
        result_queue: Any) -> None:
    try:
        descriptor = VerifierDescriptor.from_dict(descriptor_payload)
        registry = VerifierRegistry()
        registry.register(descriptor, _cross_process_multi_parent_verifier)
        session = ChatSession(
            Path(journal_root), adapter=_FakeModel(), executor=_FakeExecutor(),
            session_id=session_id, engineer_batch_verifier_registry=registry)
        try:
            finalized = session._finalize_verified_engineer_goal()
            state = GoalState.from_dict(json.loads(
                (session.journal_dir / "goal-state.json").read_text(
                    encoding="utf-8")))
            result_queue.put({
                "finalized": finalized,
                "status": state.status,
                "phase": state.phase,
                "reason": state.reason,
            })
        finally:
            session.close()
    except Exception as exc:
        result_queue.put({"error": f"{type(exc).__name__}: {exc}"})


class _FakeModel:
    model = "offline-model"
    output_token_limit = 4096

    def __init__(self, text: str = "done", delay: float = 0.0,
                 input_tokens: int | None = None,
                 output_tokens: int | None = None) -> None:
        self.text = text
        self.delay = delay
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.calls = 0

    def complete(self, messages):
        return self._response()

    def complete_with_context(self, messages, request_context):
        return self._response()

    def _response(self):
        if self.delay:
            time.sleep(self.delay)
        self.calls += 1
        return ModelResponse(
            text=self.text,
            history_items=({"role": "assistant", "content": self.text},),
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


class _ToolBindingFakeModel(_FakeModel):
    def __init__(self):
        super().__init__()
        self._tool_specs = dict(WEB_TOOL_SPECS)
        self.tool_spec_history = []

    def set_tool_specs(self, tool_specs):
        current = dict(tool_specs or {})
        self._tool_specs = current
        self.tool_spec_history.append(current)


class _AdvisorFakeModel(_FakeModel):
    model = "deepseek-v4.1-flash-1214"

    def __init__(self, required_evidence: tuple[str, ...] = ("tool_success",)):
        super().__init__()
        self.last_context = None
        self.last_messages = None
        self.required_evidence = tuple(required_evidence)

    def complete_with_context(self, messages, request_context):
        self.last_messages = list(messages)
        self.last_context = request_context
        return ModelResponse(text=json.dumps({
            "schema_version": 1,
            "goal_id": "goal-plan",
            "generation": 1,
            "steps": [{
                "task_id": "goal-plan:step-1",
                "step_id": "step-1",
                "objective": "读取授权文件",
                "authorization_scope": ["workspace/a.txt"],
                "prohibitions": ["不得读取其他路径"],
                "acceptance": "返回文件内容",
                "tool_allowlist": ["read_file"],
                "path_allowlist": ["workspace/a.txt"],
                "acceptance_rubric": [{
                    "rubric_id": "read",
                    "pass_condition": "工具成功返回内容",
                    "required_evidence": list(self.required_evidence),
                    "rubric_version": 1,
                }],
                "required_evidence": list(self.required_evidence),
                "report_schema": "oi.engineer.report.v1",
            }],
        }, ensure_ascii=False), input_tokens=10, output_tokens=20,
                                  finish_reason="stop")


class _OverBudgetAdvisorFakeModel(_AdvisorFakeModel):
    def complete_with_context(self, messages, request_context):
        response = super().complete_with_context(messages, request_context)
        return ModelResponse(
            text=response.text,
            history_items=response.history_items,
            input_tokens=100,
            output_tokens=100,
            finish_reason=response.finish_reason,
        )


class _RetryAdvisorFakeModel(_AdvisorFakeModel):
    def __init__(self, first_kind: str = "incomplete"):
        super().__init__()
        self.first_kind = first_kind
        self.plan_calls = 0

    def complete_with_context(self, messages, request_context):
        self.plan_calls += 1
        if self.plan_calls == 1 and self.first_kind == "incomplete":
            self.last_messages = list(messages)
            self.last_context = request_context
            return ModelResponse(
                text="", input_tokens=10, output_tokens=32,
                incomplete=True, finish_reason="length",
            )
        if self.plan_calls == 1 and self.first_kind == "refusal":
            self.last_messages = list(messages)
            self.last_context = request_context
            return ModelResponse(
                text="", input_tokens=10, output_tokens=8,
                blocked=True, error_kind="MODEL_REFUSAL",
                finish_reason="refusal",
            )
        if self.plan_calls == 1 and self.first_kind == "filter":
            self.last_messages = list(messages)
            self.last_context = request_context
            return ModelResponse(
                text="", input_tokens=10, output_tokens=8,
                error_kind="PROVIDER_CONTENT_FILTER",
                finish_reason="content_filter",
            )
        if self.plan_calls == 1 and self.first_kind == "invalid":
            self.last_messages = list(messages)
            self.last_context = request_context
            return ModelResponse(
                text="{", input_tokens=10, output_tokens=8,
                finish_reason="stop",
            )
        if self.plan_calls == 1 and self.first_kind == "invalid_missing":
            self.last_messages = list(messages)
            self.last_context = request_context
            return ModelResponse(text="{}", finish_reason="stop")
        if self.plan_calls == 1 and self.first_kind in {
                "unauthorized_tool", "wrong_goal"}:
            self.last_messages = list(messages)
            self.last_context = request_context
            response = super().complete_with_context(messages, request_context)
            plan = json.loads(response.text)
            if self.first_kind == "unauthorized_tool":
                plan["steps"][0]["tool_allowlist"] = ["write_file", "read_file"]
            else:
                plan["goal_id"] = "other-goal"
            return ModelResponse(
                text=json.dumps(plan, ensure_ascii=False),
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                finish_reason=response.finish_reason,
            )
        if self.plan_calls == 1 and self.first_kind == "transport":
            self.last_messages = list(messages)
            self.last_context = request_context
            raise ModelRequestError("transport", kind="connection")
        return super().complete_with_context(messages, request_context)


def _replan_next_plan(
        *, goal_id: str = "goal-web", generation: int = 2,
        paths: tuple[str, ...] = ("workspace/a.txt",),
        tools: tuple[str, ...] = ("read_file",),
        required_evidence: tuple[str, ...] = ("tool_success",)) -> dict:
    return {
        "schema_version": 1,
        "goal_id": goal_id,
        "generation": generation,
        "steps": [{
            "task_id": f"{goal_id}:step-{generation}",
            "step_id": f"step-{generation}",
            "objective": "复核授权文件",
            "authorization_scope": list(paths),
            "prohibitions": ["read unauthorized paths"],
            "acceptance": "返回受限证据",
            "tool_allowlist": list(tools),
            "path_allowlist": list(paths),
            "acceptance_rubric": [{
                "rubric_id": "read",
                "pass_condition": "工具成功返回内容",
                "required_evidence": list(required_evidence),
                "rubric_version": 1,
            }],
            "required_evidence": list(required_evidence),
            "report_schema": "oi.engineer.report.v1",
        }],
    }


class _ReplanAdvisorFakeModel(_FakeModel):
    model = "deepseek-v4.1-flash-1214"

    def __init__(self, *, goal_id: str = "goal-web", generation: int = 2,
                 paths: tuple[str, ...] = ("workspace/a.txt",),
                 tools: tuple[str, ...] = ("read_file",),
                 required_evidence: tuple[str, ...] = ("tool_success",)) -> None:
        super().__init__()
        self.plan_goal_id = goal_id
        self.plan_generation = generation
        self.plan_paths = tuple(paths)
        self.plan_tools = tuple(tools)
        self.plan_required_evidence = tuple(required_evidence)
        self.last_messages = None
        self.last_context = None

    def complete_with_context(self, messages, request_context):
        self.calls += 1
        self.last_messages = list(messages)
        self.last_context = request_context
        plan = _replan_next_plan(
            goal_id=self.plan_goal_id, generation=self.plan_generation,
            paths=self.plan_paths, tools=self.plan_tools,
            required_evidence=self.plan_required_evidence)
        return ModelResponse(
            text=json.dumps(plan, ensure_ascii=False),
            input_tokens=12, output_tokens=24, finish_reason="stop",
        )


class _FakeExecutor:
    def execute(self, call):
        return "ok"


class _BatchFuture:
    def __init__(self, child_id: str) -> None:
        self.child_id = child_id
        self.done_state = False

    def done(self) -> bool:
        return self.done_state


class _BatchDispatcher:
    def __init__(self, parent_run_id: str) -> None:
        self._parent_run_id = parent_run_id


class _TrackingSubagentBridge:
    def __init__(self, *, fail_bind: bool = False) -> None:
        self._dispatcher = None
        self.bind_calls = []
        self.fail_bind = fail_bind
        self.finish_calls = 0

    @property
    def dispatcher(self):
        return self._dispatcher

    @dispatcher.setter
    def dispatcher(self, value):
        self._dispatcher = value

    def bind(self, budget, parent_run_id):
        self.bind_calls.append((budget, parent_run_id))
        if self.fail_bind:
            raise RuntimeError("subagent bind failed")
        self._dispatcher = _BatchDispatcher(parent_run_id)

    def finish_run(self):
        self.finish_calls += 1


class _BatchBridge:
    def __init__(self, *, before_dispatch=None) -> None:
        self._dispatcher = object()
        self._before_dispatch = before_dispatch
        self.calls = []
        self.metadata = []
        self.futures = []

    @property
    def dispatcher(self):
        callback = self._before_dispatch
        if callback is not None:
            self._before_dispatch = None
            callback()
        return self._dispatcher

    @dispatcher.setter
    def dispatcher(self, value):
        self._dispatcher = value

    def start_engineers(self, envelopes, **kwargs):
        items = tuple(envelopes)
        self.calls.append((items, dict(kwargs)))
        self.metadata.append([
            engineer_subagent_request(item).metadata for item in items
        ])
        self.futures = [
            _BatchFuture(f"child-{index + 1}")
            for index in range(len(items))
        ]
        return tuple(self.futures)


class _ReconcileBridge(_BatchBridge):
    def __init__(self, *, parent_run_id: str = "parent-run",
                 snapshot_records=()) -> None:
        super().__init__()
        self._dispatcher = _BatchDispatcher(parent_run_id)
        self.snapshot_records = list(snapshot_records)

    def snapshot(self):
        return [dict(record) for record in self.snapshot_records]


class _NamedReconcileBridge(_ReconcileBridge):
    def __init__(self, *, child_id: str,
                 parent_run_id: str = "parent-run") -> None:
        super().__init__(parent_run_id=parent_run_id)
        self._named_child_id = child_id

    def start_engineers(self, envelopes, **kwargs):
        items = tuple(envelopes)
        self.calls.append((items, dict(kwargs)))
        future = _BatchFuture(self._named_child_id)
        self.futures = [future]
        return (future,)


class _AutoReconcileBridge(_ReconcileBridge):
    def __init__(self, *, parent_run_id: str = "parent-run",
                 fail_once_child_ids=(), result_status: str = "completed") -> None:
        super().__init__(parent_run_id=parent_run_id)
        self.result_calls = []
        self.records = {}
        self.fail_once_child_ids = set(fail_once_child_ids)
        self.failed_child_ids = set()
        self.result_status = result_status

    def result(self, child_id: str):
        self.result_calls.append(child_id)
        if (child_id in self.fail_once_child_ids
                and child_id not in self.failed_child_ids):
            self.failed_child_ids.add(child_id)
            raise RuntimeError("temporary bridge result failure")
        self.records[child_id] = {
            "child_id": child_id, "status": self.result_status,
        }
        return self.result_status, None, ""

    def snapshot(self):
        return [dict(record) for record in self.records.values()]


class _GoalRoutingHub:
    def __init__(self) -> None:
        self.events = []

    def publish(self, kind: str, **payload) -> None:
        self.events.append({"kind": kind, **payload})


class _GoalRoutingSession:
    def __init__(self) -> None:
        self.session_id = "goal-routing-session"
        self.messages = []
        self.status = ""
        self.lock = threading.RLock()
        self.hub = _GoalRoutingHub()
        self.last_run = {}
        self._run_input_tokens = 0
        self._run_output_tokens = 0
        self.goal_verifier = None
        self.engineer_batch_verifier = None
        self.adapter = type(
            "_NoOpAdapter", (), {"model_switches": 0, "retry_calls": 0}
        )()


def _wait_idle(session: ChatSession) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not session.busy:
            return
        time.sleep(0.01)
    raise AssertionError("session did not become idle")


def _post(base: str, path: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + path,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        response = urllib.request.urlopen(request, timeout=5)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()
    with response:
        return response.status, json.loads(response.read().decode("utf-8"))


def _read_sse_event(response) -> dict:
    data = None
    while True:
        line = response.readline()
        if not line:
            raise AssertionError("SSE stream closed before an event")
        text = line.decode("utf-8").rstrip("\r\n")
        if text.startswith("data: "):
            data = json.loads(text[6:])
        elif not text and data is not None:
            return data


class SvitConfigTests(unittest.TestCase):
    def test_resolve_svip_reads_only_allowed_variables_and_keeps_key_out_of_public_data(self):
        accessed = []

        class _Env(dict):
            def get(self, key, default=None):
                accessed.append(key)
                return super().get(key, default)

        config = resolve_svip_config(_Env({
            "SVIP_BASE_URL": "https://svip.example/v1/",
            "SVIP_MODEL_NAME": "svip-model",
            "SVIP_API_KEY": "svip-secret-value",
            "LLM_API_KEY": "must-not-be-read",
        }))
        self.assertEqual(set(accessed), {
            "SVIP_BASE_URL", "SVIP_MODEL_NAME", "SVIP_API_KEY"})
        self.assertEqual(config["source"], "svip")
        self.assertEqual(config["base_url"], "https://svip.example/v1")
        self.assertEqual(config["model"], "svip-model")

        partial = resolve_svip_config(_Env({
            "SVIP_BASE_URL": "https://svip.example/v1",
            "SVIP_MODEL_NAME": "svip-model",
        }))
        self.assertEqual(partial["source"], "partial")
        self.assertEqual(partial["base_url"], "")
        self.assertEqual(partial["model"], "")
        self.assertEqual(partial["api_key"], "")

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SVIP_BASE_URL": "https://svip.example/v1",
                "SVIP_MODEL_NAME": "svip-model",
                "SVIP_API_KEY": "svip-secret-value",
            }, clear=True):
            session = ChatSession(Path(tmp), use_journal=False, defer_catalog=True)
            try:
                self.assertEqual(session.adapter.api_key, "svip-secret-value")
                public = json.dumps(session.providers.snapshot(), ensure_ascii=False)
                self.assertNotIn("svip-secret-value", public)
                layout_path = Path(tmp) / "providers.json"
                if layout_path.is_file():
                    self.assertNotIn("svip-secret-value",
                                     layout_path.read_text(encoding="utf-8"))
            finally:
                session.close()

    def test_complete_svip_overrides_stale_default_provider_layout(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SVIP_BASE_URL": "https://svip.example/v1",
                "SVIP_MODEL_NAME": "svip-model",
                "SVIP_API_KEY": "svip-secret-value",
            }, clear=True):
            workspace = Path(tmp)
            (workspace / "providers.json").write_text(json.dumps({
                "schema_version": 1,
                "active": "default",
                "providers": [{
                    "id": "default", "name": "old",
                    "base_url": "http://127.0.0.1:3425/v1",
                    "model": "old-model", "api_format": "anthropic",
                }],
            }), encoding="utf-8")
            session = ChatSession(workspace, use_journal=False, defer_catalog=True)
            try:
                self.assertEqual(session.adapter.base_url, "https://svip.example/v1")
                self.assertEqual(session.adapter.model, "svip-model")
                self.assertEqual(session.adapter.api_key, "svip-secret-value")
                self.assertEqual(session.providers.active.api_format, "openai")
                layout = json.loads((workspace / "providers.json").read_text(encoding="utf-8"))
                self.assertEqual(layout["providers"][0]["base_url"], "http://127.0.0.1:3425/v1")
                self.assertNotIn("svip-secret-value", json.dumps(layout))
            finally:
                session.close()

    def test_goal_start_blocks_without_svip_before_goal_or_model_request(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            session = ChatSession(Path(tmp), use_journal=True, defer_catalog=True)
            try:
                with patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as start, \
                        patch.object(session.adapter, "complete",
                                     side_effect=AssertionError("model call")) as complete, \
                        patch.object(session.adapter, "complete_with_context",
                                     side_effect=AssertionError("model call")) as complete_with_context:
                    result = session.goal_action({
                        "action": "start", "objective": "objective",
                        "acceptance": "acceptance",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"],
                                 "svip_configuration_required")
                self.assertIsNone(session.goal_snapshot()["goal"])
                self.assertFalse(start.called)
                self.assertFalse(complete.called)
                self.assertFalse(complete_with_context.called)
                blocked = [event for event in session.hub.snapshot()
                           if event.get("kind") == "goal_start_blocked"]
                self.assertEqual(len(blocked), 1)
                self.assertEqual(blocked[0]["classification"], "CAPABILITY_GAP")
                self.assertEqual(blocked[0]["error_code"],
                                 "svip_configuration_required")
                self.assertEqual(blocked[0]["phase"], "capability")
                self.assertEqual(blocked[0]["next_action"],
                                 "resolve_capability_gap")
                self.assertEqual(blocked[0]["route_action"],
                                 "resolve_capability_gap")
                self.assertEqual(blocked[0]["session_id"], session.session_id)
                self.assertIn("goal_start_blocked", GOAL_EVENT_KINDS)
                self.assertNotIn("model call", json.dumps(blocked))
            finally:
                session.close()

    def test_goal_start_blocks_partial_svip_and_durable_resume_uses_same_error(self):
        partial_key = "partial-secret"
        with TemporaryDirectory() as tmp, patch.dict(
                os.environ, {"SVIP_API_KEY": partial_key}, clear=True):
            session = ChatSession(Path(tmp), use_journal=True, defer_catalog=True)
            try:
                with patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as start:
                    result = session.goal_action({
                        "action": "start", "objective": "objective",
                        "acceptance": "acceptance",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"],
                                 "svip_configuration_incomplete")
                self.assertIsNone(session.goal_snapshot()["goal"])
                self.assertFalse(start.called)
                with session.lock:
                    session._goal = {"goal_id": "persisted-goal"}
                accepted, error = session._start_durable_goal("resume prompt")
                self.assertFalse(accepted)
                self.assertEqual(error, result["error"])
                public = json.dumps(
                    {"result": result, "events": session.hub.snapshot()},
                    ensure_ascii=False)
                self.assertNotIn(partial_key, public)
            finally:
                session.close()

    def test_goal_guard_allows_explicit_provider_and_injected_adapter(self):
        with patch.dict(os.environ, {}, clear=True):
            with TemporaryDirectory() as tmp:
                session = ChatSession(
                    Path(tmp), base_url="https://offline.example/v1",
                    model="offline-model", defer_catalog=True)
                try:
                    self.assertIsNone(session._goal_svip_guard())
                    with patch(
                            "harness.tools.web_chat.server.GoalController.run_durable",
                            return_value={
                                "status": "completed", "run_id": "offline-run",
                                "phase": "done", "next_action": "", "reason": "",
                            }):
                        result = session.goal_action({
                            "action": "start", "objective": "objective",
                            "acceptance": "acceptance",
                        })
                    self.assertTrue(result["ok"])
                    _wait_idle(session)
                finally:
                    session.close()

            with TemporaryDirectory() as tmp:
                adapter = _FakeModel()
                adapter.model = "offline-model"
                session = ChatSession(
                    Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                    defer_catalog=True)
                try:
                    self.assertIsNone(session._goal_svip_guard())
                    result = session.goal_action({
                        "action": "start", "objective": "objective",
                        "acceptance": "acceptance",
                    })
                    self.assertTrue(result["ok"])
                    _wait_idle(session)
                finally:
                    session.close()

    def test_automatic_context_handoff_keeps_busy_until_continuation_starts(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", defer_catalog=True)
            first_finished = threading.Event()
            second_started = threading.Event()
            release_second = threading.Event()
            calls = 0

            def run_durable(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    first_finished.set()
                    return {
                        "status": "paused", "phase": "context_handoff",
                        "reason": "advisor context threshold reached",
                    }
                second_started.set()
                release_second.wait(timeout=5)
                return {
                    "status": "completed", "phase": "done",
                    "next_action": "", "reason": "verified",
                }

            try:
                with patch(
                        "harness.tools.web_chat.server.GoalController.run_durable",
                        side_effect=run_durable):
                    result = session.goal_action({
                        "action": "start", "objective": "objective",
                        "acceptance": "acceptance",
                    })
                    self.assertTrue(result["ok"])
                    self.assertTrue(first_finished.wait(timeout=2))
                    self.assertTrue(second_started.wait(timeout=2))
                    self.assertTrue(session.busy)
                    release_second.set()
                    _wait_idle(session)
                self.assertEqual(calls, 2)
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "completed")
            finally:
                release_second.set()
                session.close()

    def test_automatic_context_handoff_replaces_cancel_event_per_beat(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", defer_catalog=True)
            first_event = None
            second_event = None
            first_finished = threading.Event()
            second_started = threading.Event()
            release_second = threading.Event()
            calls = 0

            def run_durable(*args, **kwargs):
                nonlocal calls, first_event, second_event
                calls += 1
                if calls == 1:
                    first_event = session.cancel_event
                    first_finished.set()
                    return {
                        "status": "paused", "phase": "context_handoff",
                        "reason": "advisor context threshold reached",
                    }
                second_event = session.cancel_event
                second_started.set()
                release_second.wait(timeout=5)
                return {
                    "status": "completed", "phase": "done",
                    "next_action": "", "reason": "verified",
                }

            try:
                with patch(
                        "harness.tools.web_chat.server.GoalController.run_durable",
                        side_effect=run_durable):
                    result = session.goal_action({
                        "action": "start", "objective": "objective",
                        "acceptance": "acceptance",
                    })
                    self.assertTrue(result["ok"])
                    self.assertTrue(first_finished.wait(timeout=2))
                    self.assertTrue(second_started.wait(timeout=2))
                    self.assertIsNot(first_event, second_event)
                    first_event.set()
                    self.assertTrue(first_event.is_set())
                    self.assertFalse(second_event.is_set())
                    release_second.set()
                    _wait_idle(session)
                self.assertEqual(calls, 2)
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "completed")
            finally:
                release_second.set()
                session.close()

    def test_repeated_context_handoff_does_not_start_automatic_continuation(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", defer_catalog=True)
            finished = threading.Event()
            calls = 0

            def run_durable(*args, **kwargs):
                nonlocal calls
                calls += 1
                finished.set()
                return {
                    "status": "paused", "phase": "context_handoff",
                    "next_action": "takeover",
                    "reason": "context_handoff_repeated_digest",
                }

            try:
                with patch(
                        "harness.tools.web_chat.server.GoalController.run_durable",
                        side_effect=run_durable), \
                        patch.object(
                            session, "_resume_context_handoff",
                        ) as resume:
                    result = session.goal_action({
                        "action": "start", "objective": "objective",
                        "acceptance": "acceptance",
                    })
                    self.assertTrue(result["ok"])
                    self.assertTrue(finished.wait(timeout=2))
                    _wait_idle(session)
                self.assertEqual(calls, 1)
                resume.assert_not_called()
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["phase"], "context_handoff")
                self.assertEqual(goal["next_action"], "replan")
                self.assertIs(goal["handoff_confirmed"], False)
                self.assertEqual(
                    goal["reason"], "context_handoff_repeated_digest")
                self.assertFalse(session.busy)
                self.assertFalse(session._handoff_transitioning)
            finally:
                session.close()

    def test_goal_controller_and_session_share_cancel_event_per_beat(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", defer_catalog=True)
            observed: list[tuple[threading.Event, threading.Event]] = []
            first_finished = threading.Event()
            second_finished = threading.Event()
            calls = 0

            def run_durable(controller, *args, **kwargs):
                nonlocal calls
                calls += 1
                observed.append((controller.cancel_event, session.cancel_event))
                if calls == 1:
                    first_finished.set()
                    return {
                        "status": "paused", "phase": "context_handoff",
                        "reason": "advisor context threshold reached",
                    }
                second_finished.set()
                return {
                    "status": "completed", "phase": "done",
                    "next_action": "", "reason": "verified",
                }

            try:
                with patch(
                        "harness.tools.web_chat.server.GoalController.run_durable",
                        autospec=True, side_effect=run_durable):
                    result = session.goal_action({
                        "action": "start", "objective": "objective",
                        "acceptance": "acceptance",
                    })
                    self.assertTrue(result["ok"])
                    self.assertTrue(first_finished.wait(timeout=2))
                    self.assertTrue(second_finished.wait(timeout=2))
                    _wait_idle(session)
                self.assertEqual(calls, 2)
                self.assertEqual(len(observed), 2)
                for controller_event, session_event in observed:
                    self.assertIs(controller_event, session_event)
                self.assertIsNot(observed[0][0], observed[1][0])
                self.assertFalse(observed[0][0].is_set())
                self.assertFalse(observed[1][0].is_set())
            finally:
                session.close()

    def _assert_paused_svip_action_blocked(self, env: dict[str, str],
                                           action: str, expected_code: str):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=True):
            session = ChatSession(Path(tmp), use_journal=True, defer_catalog=True)
            try:
                session._goal = {
                    "goal_id": f"paused-{action}", "objective": "objective",
                    "acceptance": "acceptance", "status": "paused",
                    "phase": "verification", "next_action": action,
                    "generation": 2, "can_resume": True,
                    "reason": f"awaiting {action}",
                }
                before = session.goal_snapshot()["goal"]
                with patch.object(session, "recover_session",
                                  side_effect=AssertionError("recovery call")) as recover, \
                        patch.object(session, "_start_durable_goal",
                                     side_effect=AssertionError("runner call")) as starter, \
                        patch.object(session.adapter, "complete",
                                     side_effect=AssertionError("model call")) as complete, \
                        patch.object(session.adapter, "complete_with_context",
                                     side_effect=AssertionError("model call")) as complete_with_context:
                    payload = {"action": action}
                    if action == "resume":
                        payload["message"] = "continue"
                    result = session.goal_action(payload)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], expected_code)
                self.assertEqual(result["goal"], before)
                self.assertEqual(session.goal_snapshot()["goal"], before)
                self.assertFalse(recover.called)
                self.assertFalse(starter.called)
                self.assertFalse(complete.called)
                self.assertFalse(complete_with_context.called)
                blocked = [event for event in session.hub.snapshot()
                           if event.get("kind") == "goal_start_blocked"]
                self.assertEqual(len(blocked), 1)
                self.assertEqual(blocked[0]["classification"], "CAPABILITY_GAP")
                self.assertEqual(blocked[0]["error_code"], expected_code)
                self.assertEqual(blocked[0]["session_id"], session.session_id)
                for value in env.values():
                    self.assertNotIn(value, json.dumps(blocked, ensure_ascii=False))
            finally:
                session.close()

    def test_none_svip_paused_goal_resume_is_blocked_without_state_or_model_change(self):
        self._assert_paused_svip_action_blocked(
            {}, "resume", "svip_configuration_required")

    def test_none_svip_paused_goal_recover_is_blocked_without_state_or_model_change(self):
        self._assert_paused_svip_action_blocked(
            {}, "recover", "svip_configuration_required")

    def test_partial_svip_paused_goal_resume_is_blocked_without_state_or_model_change(self):
        self._assert_paused_svip_action_blocked(
            {"SVIP_BASE_URL": "https://svip.example/v1"},
            "resume", "svip_configuration_incomplete")

    def test_partial_svip_paused_goal_recover_is_blocked_without_state_or_model_change(self):
        self._assert_paused_svip_action_blocked(
            {"SVIP_BASE_URL": "https://svip.example/v1"},
            "recover", "svip_configuration_incomplete")

    def test_automatic_context_handoff_uses_svip_block_event_and_stays_paused(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            session = ChatSession(Path(tmp), use_journal=True, defer_catalog=True)
            try:
                session._goal = {
                    "goal_id": "handoff-none",
                    "objective": "objective",
                    "acceptance": "acceptance",
                    "status": "paused",
                    "phase": "context_handoff",
                    "next_action": "resume",
                    "generation": 2,
                    "can_resume": True,
                    "reason": "context handoff requires takeover",
                }
                with patch.object(session, "_start_durable_goal",
                                  side_effect=AssertionError("runner call")) as starter, \
                        patch.object(session.adapter, "complete",
                                     side_effect=AssertionError("model call")) as complete, \
                        patch.object(session.adapter, "complete_with_context",
                                     side_effect=AssertionError("model call")) as complete_with_context:
                    session._resume_context_handoff("continue handoff")
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["next_action"], "resume")
                self.assertIn("svip_configuration_required", goal["reason"])
                self.assertFalse(starter.called)
                self.assertFalse(complete.called)
                self.assertFalse(complete_with_context.called)
                blocked = [event for event in session.hub.snapshot()
                           if event.get("kind") == "goal_start_blocked"]
                self.assertEqual(len(blocked), 1)
                self.assertEqual(blocked[0]["classification"], "CAPABILITY_GAP")
                self.assertEqual(blocked[0]["error_code"],
                                 "svip_configuration_required")
                self.assertEqual(blocked[0]["session_id"], session.session_id)
            finally:
                session.close()


class GoalWebContractTests(unittest.TestCase):
    @staticmethod
    def _bundle(task_id: str = "web-goal-task:web-chat:goal-web",
                prompt_profile: PromptProfile | None = None, *,
                step_id: str = "step-1", path: str = "workspace/a.txt",
                intent_id: str = "intent-web",
                tool_name: str = "read_file",
                required_evidence: tuple[str, ...] = ("tool_success",),
                tool_names: tuple[str, ...] | None = None,
                paths: tuple[str, ...] | None = None,
                budget_contract: EngineerBudgetContract | None = None,
                ) -> GoalContractBundle:
        allowed_tools = tuple(sorted(tool_names or (tool_name,)))
        allowed_paths = tuple(sorted(paths or (path,)))
        intent = IntentSlice(
            intent_id=intent_id, parent_goal_id="goal-web",
            parent_intent_hash="a" * 64, step_id=step_id,
            objective="只读取授权文件", authorization_scope=allowed_paths,
            prohibitions=("read unauthorized paths",), acceptance="file exists",
            status="verified", evidence_refs=("intent_verified",), generation=1,
        )
        envelope = EngineerTaskEnvelope(
            task_id=task_id, goal_id="goal-web", generation=1,
            intent_slice=intent, tool_allowlist=allowed_tools,
            path_allowlist=allowed_paths,
            acceptance_rubric=(BinaryRubric(
                "exists", "authorized file is readable", required_evidence,
            ),), required_evidence=required_evidence,
            report_schema="oi.engineer.report.v1",
            prompt_profile=prompt_profile,
            budget_contract=budget_contract,
        )
        return GoalContractBundle(intent, envelope)

    def test_automatic_binary_grade_rebuilds_completed_receipts_from_journal(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "a.txt").write_text("ok", encoding="utf-8")
            bundle = self._bundle(
                task_id="journal-task", path="a.txt",
                required_evidence=("path_allowlist", "tool_success"),
            )

            class _Store:
                def __init__(self, rows):
                    self.rows = rows

                def list_tool_invocations(self, run_id):
                    return [row for row in self.rows if row.get("run_id") == run_id]

            row = {
                "run_id": "run-1", "call_id": "call-1", "ordinal": 0,
                "name": "read_file", "arguments": {"path": "a.txt"},
                "state": "completed",
                "result": {
                    "call_id": "call-1", "name": "read_file", "output": "ok",
                    "status": "completed", "error": "",
                    "side_effect_unknown": False, "exit_code": None,
                },
            }
            session = SimpleNamespace(
                session_id="web-chat", workspace=workspace,
                store=_Store([row]), _runtime_tool_specs=WEB_TOOL_SPECS,
            )
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="read", contract_bundle=bundle)
            bridge._last_run_id = "run-1"
            result = RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=2,
                tool_calls=(), tool_results=(), run_id="run-1",
            )

            grade = bridge._automatic_binary_grade(result)

            self.assertIsNotNone(grade)
            self.assertEqual(grade.status, "accepted")
            self.assertEqual(grade.evidence_refs, ("path_allowlist", "tool_success"))

            row["state"] = "running"
            self.assertIsNone(bridge._automatic_binary_grade(result))

    def test_automatic_binary_grade_fills_empty_output_from_journal(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "a.txt").write_text("ok", encoding="utf-8")
            digest = hashlib.sha256(b"ok").hexdigest()
            bundle = self._bundle(
                task_id="journal-output-task", path="a.txt",
                required_evidence=(
                    "tool_output_sha256",
                    f"tool_output_sha256:call-1:{digest}",
                ),
            )

            class _Store:
                def __init__(self, rows):
                    self.rows = rows

                def list_tool_invocations(self, run_id):
                    return [row for row in self.rows if row.get("run_id") == run_id]

            row = {
                "run_id": "run-2", "call_id": "call-1", "ordinal": 0,
                "name": "read_file", "arguments": {"path": "a.txt"},
                "state": "result_committed",
                "result": {
                    "call_id": "call-1", "name": "read_file", "output": "ok",
                    "status": "completed", "error": "",
                    "side_effect_unknown": False, "exit_code": None,
                },
            }
            session = SimpleNamespace(
                session_id="web-chat", workspace=workspace,
                store=_Store([row]), _runtime_tool_specs=WEB_TOOL_SPECS,
            )
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="read", contract_bundle=bundle)
            bridge._last_run_id = "run-1"
            call = ToolCall(
                id="call-1", name="read_file", arguments={"path": "a.txt"})
            result = RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=2,
                tool_calls=(call,),
                tool_results=(ToolResult(
                    call_id="call-1", name="read_file", output="",
                ),),
                run_id="run-2",
            )

            grade = bridge._automatic_binary_grade(result)

            self.assertIsNotNone(grade)
            self.assertEqual(grade.status, "accepted")
            score_evidence_refs = grade.item_scores[0].evidence_refs
            self.assertIn("tool_output_sha256", score_evidence_refs)
            self.assertIn(
                f"tool_output_sha256:call-1:{digest}", score_evidence_refs)

            row["state"] = "running"
            self.assertIsNone(bridge._journal_tool_receipts(result))
            grade = bridge._automatic_binary_grade(result)
            self.assertIsNotNone(grade)
            self.assertEqual(grade.status, "rejected")
            self.assertNotIn(
                "tool_output_sha256", grade.item_scores[0].evidence_refs)

            row["state"] = "result_committed"
            row["result"]["output"] = ""
            grade = bridge._automatic_binary_grade(result)
            self.assertIsNotNone(grade)
            self.assertEqual(grade.status, "rejected")
            self.assertNotIn(
                "tool_output_sha256", grade.item_scores[0].evidence_refs)

    def _bundle_with_pending_handoff(
            self, prompt_profile: PromptProfile | None = None,
            paths: tuple[str, ...] | None = None,
            ) -> GoalContractBundle:
        base = self._bundle(prompt_profile=prompt_profile, paths=paths)
        digest_text = "[COMPACTED CONTEXT]\n- pending handoff"
        model_id = (
            prompt_profile.model_id
            if prompt_profile is not None else "offline-model"
        )
        handoff = ContextHandoff(
            handoff_id="handoff-web-resume",
            source_provider="openai", source_model_id=model_id,
            target_provider="openai", target_model_id=model_id,
            source_generation=base.intent_slice.generation,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256=hashlib.sha256(
                digest_text.encode("utf-8")).hexdigest(),
            handoff_mode="replay_prefix", context_window_tokens=2048,
            observed_ratio=0.8, threshold_ratio=0.8,
            reason="pending test handoff",
            context_digest_text=digest_text,
        )
        return GoalContractBundle(
            base.intent_slice, base.engineer_envelope, handoff)

    def test_resume_with_pending_handoff_does_not_preconfirm_before_runtime(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            session.goal_contract_bundle = bundle
            session._goal = {
                "goal_id": bundle.intent_slice.parent_goal_id,
                "objective": bundle.intent_slice.objective,
                "acceptance": bundle.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "intent_hash": bundle.intent_hash,
                "envelope_hash": bundle.envelope_hash,
                "handoff_id": bundle.handoff_id,
                "execution": {"budget": {"max_tokens": 100}},
            }
            try:
                with patch.object(
                    session, "_rebind_persisted_handoff_locked",
                ), patch(
                    "harness.tools.web_chat.server.GoalController.confirm_handoff",
                ) as confirm, patch(
                    "harness.tools.web_chat.server.GoalController.run_durable",
                    return_value={
                        "status": "completed", "phase": "done",
                        "reason": "verified", "next_action": "",
                    },
                ) as run:
                    accepted, error = session._start_durable_goal(
                        "continue", resume=True)
                    self.assertTrue(accepted, error)
                    self.assertEqual(error, "")
                    _wait_idle(session)
                confirm.assert_not_called()
                run.assert_called_once()
            finally:
                session.close()

    def test_handoff_replan_requires_confirmed_paused_handoff(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            session.goal_contract_bundle = bundle
            session._goal = {
                "goal_id": bundle.intent_slice.parent_goal_id,
                "objective": bundle.intent_slice.objective,
                "acceptance": bundle.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "handoff_confirmed": False,
                "intent_hash": bundle.intent_hash,
                "envelope_hash": bundle.envelope_hash,
                "handoff_id": bundle.handoff_id,
            }
            try:
                result = session.goal_action({"action": "handoff_replan"})
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "handoff_replan_not_available")
                session._goal.update(
                    handoff_confirmed=True,
                    reason="context_handoff_repeated_digest")
                with patch.object(
                        session, "_goal_replan_impl",
                        return_value={"ok": True, "proposal": {}}) as impl:
                    repeated = session.goal_action({"action": "handoff_replan"})
                self.assertTrue(repeated["ok"])
                impl.assert_called_once()
                self.assertTrue(impl.call_args.kwargs["handoff_advance"])
            finally:
                session.close()

    def test_goal_runner_finished_rejects_incomplete_handoff_snapshot(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            session.goal_contract_bundle = bundle
            session._goal = {
                "goal_id": bundle.intent_slice.parent_goal_id,
                "objective": bundle.intent_slice.objective,
                "acceptance": bundle.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "handoff_confirmed": False,
                "intent_hash": bundle.intent_hash,
                "envelope_hash": bundle.envelope_hash,
                "handoff_id": bundle.handoff_id,
            }
            try:
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps({"handoff_confirmed": True}, ensure_ascii=False),
                    encoding="utf-8")
                session._goal_runner_finished({
                    "status": "paused", "phase": "context_handoff",
                    "next_action": "takeover",
                    "reason": "context_handoff_repeated_digest",
                })
                self.assertIs(
                    session.goal_snapshot()["goal"]["handoff_confirmed"], False)
                result = session.goal_action({"action": "handoff_replan"})
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "handoff_replan_not_available")
            finally:
                session.close()

    def test_handoff_replan_rejects_same_digest_without_persisting_proposal(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            session.prompt_profile = get_builtin_prompt_profile(
                "model_prompt.deepseek.structured")
            session.goal_contract_bundle = bundle
            session._goal = {
                "goal_id": bundle.intent_slice.parent_goal_id,
                "objective": bundle.intent_slice.objective,
                "acceptance": bundle.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "handoff_confirmed": True,
                "reason": "context_handoff_repeated_digest",
                "intent_hash": bundle.intent_hash,
                "envelope_hash": bundle.envelope_hash,
                "handoff_id": bundle.handoff_id,
            }
            result = SimpleNamespace(
                accepted=True, bundles=(bundle,), classification="ADVISOR_PLAN_ACCEPTED",
                prompt_profile=session.prompt_profile, model="offline-model",
                response_sha256="response-sha", reason="",
                to_dict=lambda: {"accepted": True},
            )
            try:
                with patch("harness.tools.web_chat.server.AdvisorPlanService") as service, \
                        patch.object(session, "_goal_replan_parent_binding",
                                      return_value=({"fields": {}}, None)), \
                        patch.object(session, "_goal_plan_budget",
                                      return_value=(None, None, None)), \
                        patch.object(session, "_goal_enrich_bundles",
                                      return_value=((bundle,), None)), \
                        patch.object(session, "_goal_verifier_capability_error",
                                      return_value=None):
                    service.return_value.replan.return_value = result
                    rejected = session.goal_action({"action": "handoff_replan"})
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"], "handoff_replan_same_digest")
                self.assertIsNone(session._goal_proposal)
            finally:
                session.close()

    def test_handoff_replan_accepts_new_digest_as_pending_proposal(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            previous = self._bundle_with_pending_handoff()
            session.prompt_profile = get_builtin_prompt_profile(
                "model_prompt.deepseek.structured")
            session.goal_contract_bundle = previous
            session._goal = {
                "goal_id": previous.intent_slice.parent_goal_id,
                "objective": previous.intent_slice.objective,
                "acceptance": previous.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "handoff_confirmed": True,
                "reason": "context_handoff_repeated_digest",
                "intent_hash": previous.intent_hash,
                "envelope_hash": previous.envelope_hash,
                "handoff_id": previous.handoff_id,
            }
            old_intent = previous.intent_slice
            next_intent = replace(
                old_intent, intent_id="intent-web-next",
                parent_intent_hash=previous.intent_hash, generation=2, intent_hash="")
            next_envelope = replace(
                previous.engineer_envelope, task_id="web-goal-task:web-chat:goal-web-next",
                generation=2, intent_slice=next_intent, envelope_hash="")
            next_digest_text = "[COMPACTED CONTEXT]\n- new digest"
            next_handoff = replace(
                previous.context_handoff, handoff_id="handoff-web-next",
                source_generation=2,
                sparse_intent_hash=next_intent.intent_hash,
                context_digest_sha256=hashlib.sha256(
                    next_digest_text.encode("utf-8")).hexdigest(),
                context_digest_text=next_digest_text)
            next_bundle = GoalContractBundle(next_intent, next_envelope, next_handoff)
            result = SimpleNamespace(
                accepted=True, bundles=(previous,), classification="ADVISOR_PLAN_ACCEPTED",
                prompt_profile=session.prompt_profile, model="offline-model",
                response_sha256="response-sha", reason="",
                to_dict=lambda: {"accepted": True},
            )
            try:
                with patch("harness.tools.web_chat.server.AdvisorPlanService") as service, \
                        patch.object(session, "_goal_replan_parent_binding",
                                      return_value=({"fields": {}}, None)), \
                        patch.object(session, "_goal_plan_budget",
                                      return_value=(None, None, None)), \
                        patch.object(session, "_goal_enrich_bundles",
                                      return_value=((next_bundle,), None)), \
                        patch.object(session, "_goal_verifier_capability_error",
                                      return_value=None), \
                        patch.object(session, "_persist_goal_locked", return_value=True), \
                        patch.object(session, "_load_goal_proposal",
                                      side_effect=lambda: session._goal_proposal):
                    service.return_value.replan.return_value = result
                    accepted = session.goal_action({"action": "handoff_replan"})
                self.assertTrue(accepted["ok"])
                self.assertEqual(accepted["status"], "needs_review")
                self.assertIsNotNone(session._goal_proposal)
                self.assertEqual(session._goal_proposal["generation"], 2)
                self.assertNotEqual(
                    session._goal_proposal["handoff_id"], previous.handoff_id)
            finally:
                session.close()

    def test_handoff_replan_accepts_nonempty_authorization_scope_subsets(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            parent_paths = (
                "workspace/a.txt", "workspace/b.txt", "workspace/c.txt")
            previous = self._bundle_with_pending_handoff(paths=parent_paths)
            session.prompt_profile = get_builtin_prompt_profile(
                "model_prompt.deepseek.structured")
            session.goal_contract_bundle = previous
            session._goal = {
                "goal_id": previous.intent_slice.parent_goal_id,
                "objective": previous.intent_slice.objective,
                "acceptance": previous.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "handoff_confirmed": True,
                "reason": "context_handoff_repeated_digest",
                "intent_hash": previous.intent_hash,
                "envelope_hash": previous.envelope_hash,
                "handoff_id": previous.handoff_id,
            }

            def child_bundle(index: int, scope: tuple[str, ...]) -> GoalContractBundle:
                next_intent = replace(
                    previous.intent_slice,
                    intent_id=f"intent-web-split-{index}",
                    parent_intent_hash=previous.intent_hash,
                    step_id=f"step-split-{index}",
                    authorization_scope=scope,
                    generation=2, intent_hash="")
                next_envelope = replace(
                    previous.engineer_envelope,
                    task_id=f"web-goal-task:web-chat:goal-web-split-{index}",
                    generation=2, intent_slice=next_intent,
                    path_allowlist=scope, envelope_hash="")
                digest_text = f"[COMPACTED CONTEXT]\n- split {index}"
                next_handoff = replace(
                    previous.context_handoff,
                    handoff_id=f"handoff-web-split-{index}",
                    source_generation=2,
                    sparse_intent_hash=next_intent.intent_hash,
                    context_digest_sha256=hashlib.sha256(
                        digest_text.encode("utf-8")).hexdigest(),
                    context_digest_text=digest_text)
                return GoalContractBundle(
                    next_intent, next_envelope, next_handoff)

            next_bundles = tuple(
                child_bundle(index, (path,))
                for index, path in enumerate(parent_paths, start=1))
            self.assertTrue(all(
                bundle.intent_slice.authorization_scope
                and set(bundle.intent_slice.authorization_scope).issubset(parent_paths)
                for bundle in next_bundles))
            self.assertEqual(len({bundle.intent_hash for bundle in next_bundles}), 3)
            self.assertEqual(
                len({bundle.envelope_hash for bundle in next_bundles}), 3)
            self.assertEqual(len({
                bundle.context_handoff.context_digest_sha256
                for bundle in next_bundles
            }), 3)
            result = SimpleNamespace(
                accepted=True, bundles=(previous,), classification="ADVISOR_PLAN_ACCEPTED",
                prompt_profile=session.prompt_profile, model="offline-model",
                response_sha256="response-sha", reason="",
                to_dict=lambda: {"accepted": True},
            )
            try:
                with patch("harness.tools.web_chat.server.AdvisorPlanService") as service, \
                        patch.object(session, "_goal_replan_parent_binding",
                                      return_value=({"fields": {}}, None)), \
                        patch.object(session, "_goal_plan_budget",
                                      return_value=(None, None, None)), \
                        patch.object(session, "_goal_enrich_bundles",
                                      return_value=(next_bundles, None)), \
                        patch.object(session, "_goal_verifier_capability_error",
                                      return_value=None), \
                        patch.object(session, "_persist_goal_locked", return_value=True), \
                        patch.object(session, "_load_goal_proposal",
                                     side_effect=lambda: session._goal_proposal):
                    service.return_value.replan.return_value = result
                    accepted = session.goal_action({"action": "handoff_replan"})
                self.assertTrue(accepted["ok"])
                self.assertEqual(accepted["status"], "needs_review")
                self.assertIsNotNone(session._goal_proposal)
                self.assertEqual(session._goal_proposal["status"], "pending")
                self.assertEqual(len(session._goal_proposal["bundles"]), 3)
            finally:
                session.close()

    def test_handoff_replan_rejects_authorization_scope_outside_parent(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            parent_paths = (
                "workspace/a.txt", "workspace/b.txt", "workspace/c.txt")
            previous = self._bundle_with_pending_handoff(paths=parent_paths)
            session.prompt_profile = get_builtin_prompt_profile(
                "model_prompt.deepseek.structured")
            session.goal_contract_bundle = previous
            session._goal = {
                "goal_id": previous.intent_slice.parent_goal_id,
                "objective": previous.intent_slice.objective,
                "acceptance": previous.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "handoff_confirmed": True,
                "reason": "context_handoff_repeated_digest",
                "intent_hash": previous.intent_hash,
                "envelope_hash": previous.envelope_hash,
                "handoff_id": previous.handoff_id,
            }
            outside = ("workspace/outside.txt",)
            next_intent = replace(
                previous.intent_slice,
                intent_id="intent-web-outside",
                parent_intent_hash=previous.intent_hash,
                step_id="step-outside", authorization_scope=outside,
                generation=2, intent_hash="")
            next_envelope = replace(
                previous.engineer_envelope,
                task_id="web-goal-task:web-chat:goal-web-outside",
                generation=2, intent_slice=next_intent,
                path_allowlist=outside, envelope_hash="")
            digest_text = "[COMPACTED CONTEXT]\n- outside path"
            next_handoff = replace(
                previous.context_handoff,
                handoff_id="handoff-web-outside", source_generation=2,
                sparse_intent_hash=next_intent.intent_hash,
                context_digest_sha256=hashlib.sha256(
                    digest_text.encode("utf-8")).hexdigest(),
                context_digest_text=digest_text)
            next_bundle = GoalContractBundle(
                next_intent, next_envelope, next_handoff)
            self.assertNotEqual(
                next_bundle.context_handoff.context_digest_sha256,
                previous.context_handoff.context_digest_sha256)
            result = SimpleNamespace(
                accepted=True, bundles=(previous,), classification="ADVISOR_PLAN_ACCEPTED",
                prompt_profile=session.prompt_profile, model="offline-model",
                response_sha256="response-sha", reason="",
                to_dict=lambda: {"accepted": True},
            )
            try:
                with patch("harness.tools.web_chat.server.AdvisorPlanService") as service, \
                        patch.object(session, "_goal_replan_parent_binding",
                                      return_value=({"fields": {}}, None)), \
                        patch.object(session, "_goal_plan_budget",
                                      return_value=(None, None, None)), \
                        patch.object(session, "_goal_enrich_bundles",
                                      return_value=((next_bundle,), None)), \
                        patch.object(session, "_goal_verifier_capability_error",
                                      return_value=None):
                    service.return_value.replan.return_value = result
                    rejected = session.goal_action({"action": "handoff_replan"})
                self.assertFalse(rejected["ok"])
                self.assertEqual(
                    rejected["error_code"], "handoff_replan_same_digest")
                self.assertIsNone(session._goal_proposal)
            finally:
                session.close()

    def test_handoff_replan_uses_non_failure_advance_path(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), base_url="https://offline.example/v1",
                model="offline-model", use_journal=True, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            session.goal_contract_bundle = bundle
            session._goal = {
                "goal_id": bundle.intent_slice.parent_goal_id,
                "objective": bundle.intent_slice.objective,
                "acceptance": bundle.intent_slice.acceptance,
                "status": "paused", "phase": "context_handoff",
                "next_action": "takeover", "generation": 1,
                "can_resume": True, "contract_bound": True,
                "handoff_confirmed": True,
                "reason": "handoff_confirmed",
                "failure_classification": "",
                "intent_hash": bundle.intent_hash,
                "envelope_hash": bundle.envelope_hash,
                "handoff_id": bundle.handoff_id,
            }
            try:
                with patch.object(
                        session, "_goal_replan_impl",
                        return_value={"ok": True, "proposal": {}}) as impl:
                    result = session.goal_action({"action": "handoff_replan"})
                self.assertTrue(result["ok"])
                impl.assert_called_once()
                self.assertTrue(impl.call_args.kwargs["handoff_advance"])
                self.assertEqual(
                    session._goal.get("failure_classification"), "")
            finally:
                session.close()

    def test_confirmation_beat_defers_subagent_bind_and_engineer_batch_until_execution(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            tracking = _TrackingSubagentBridge()
            session.subagent_bridge = tracking
            session.active_run_id = "provisional-request-run"
            session._goal = {"run_id": "provisional-request-run"}
            queued = {"action": "start_engineer_batch", "marker": "queued"}
            session._pending_engineer_batch = queued
            dispatched = []

            def start_queued(payload):
                dispatched.append({
                    "payload": payload,
                    "active_run_id": session.active_run_id,
                    "dispatcher_parent_run_id": getattr(
                        tracking.dispatcher, "_parent_run_id", ""),
                })
                return {"ok": True, "batch_id": "batch-after-confirmation"}

            try:
                with patch.object(
                        session, "_goal_start_engineer_batch",
                        side_effect=start_queued):
                    engineer_context = json.dumps({
                        "task_id": bundle.engineer_envelope.task_id,
                    })
                    confirmation_runtime = bridge.build_runtime(
                        engineer_context=engineer_context,
                        handoff_confirmation_required=True,
                    )
                    self.assertEqual(tracking.bind_calls, [])
                    self.assertIsNone(tracking.dispatcher)
                    self.assertEqual(
                        session.active_run_id, "provisional-request-run")
                    self.assertEqual(
                        session._goal["run_id"], "provisional-request-run")
                    self.assertIs(session._pending_engineer_batch, queued)
                    self.assertEqual(dispatched, [])

                    expected = HandoffConfirmation.for_contract(
                        bundle.context_handoff, bundle.intent_slice,
                        bundle.engineer_envelope,
                    )
                    decision = bridge.handle_result(RunResult(
                        status=RunStatus.COMPLETED,
                        messages=[{
                            "role": "assistant",
                            "content": json.dumps(
                                expected.to_model_payload(),
                                ensure_ascii=False),
                        }],
                        turns=1, tool_calls=(), tool_results=(),
                    ))
                    self.assertFalse(decision.stop)
                    self.assertEqual(decision.reason, "handoff_confirmed")

                    execution_runtime = bridge.build_runtime(
                        engineer_context=engineer_context,
                        handoff_confirmation_required=False,
                    )

                self.assertEqual(len(tracking.bind_calls), 1)
                self.assertEqual(
                    tracking.bind_calls[0][1], execution_runtime.run_id)
                self.assertEqual(
                    tracking.dispatcher._parent_run_id,
                    execution_runtime.run_id,
                )
                self.assertEqual(
                    session.active_run_id, execution_runtime.run_id)
                self.assertEqual(
                    session._goal["run_id"], execution_runtime.run_id)
                self.assertIsNone(session._pending_engineer_batch)
                self.assertEqual(len(dispatched), 1)
                self.assertIs(dispatched[0]["payload"], queued)
                self.assertEqual(
                    dispatched[0]["active_run_id"],
                    execution_runtime.run_id,
                )
                self.assertEqual(
                    dispatched[0]["dispatcher_parent_run_id"],
                    execution_runtime.run_id,
                )
                self.assertNotEqual(
                    confirmation_runtime.run_id, execution_runtime.run_id)
                self.assertNotEqual(
                    confirmation_runtime.run_id, "provisional-request-run")
                self.assertNotEqual(
                    execution_runtime.run_id, "provisional-request-run")
            finally:
                session.close()

    def test_confirmation_runtime_has_no_tools_and_one_model_turn(self):
        with TemporaryDirectory() as tmp:
            adapter = _ToolBindingFakeModel()
            original_tools = dict(adapter._tool_specs)
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                with patch.object(session, "_runtime", wraps=session._runtime) as runtime_factory:
                    runtime = bridge.build_runtime(
                        engineer_context=json.dumps({
                            "task_id": bundle.engineer_envelope.task_id,
                        }),
                        handoff_confirmation_required=True,
                    )
                self.assertEqual(runtime.max_turns, 1)
                self.assertEqual(dict(runtime.tool_specs), {})
                self.assertIs(
                    runtime_factory.call_args.kwargs["engineer_envelope"],
                    bundle.engineer_envelope,
                )
                self.assertIs(runtime_factory.call_args.kwargs["confirmation_only"], True)
                system_message = runtime_factory.call_args.args[0][-1]
                self.assertEqual(system_message["role"], "system")
                prompt = system_message["content"]
                self.assertIn("接管确认协议", prompt)
                self.assertIn("接管成功后才执行的工程师档案", prompt)
                self.assertIn(
                    "本节是本轮system消息中最后且优先级最高的当前动作指令",
                    prompt,
                )
                self.assertIn(
                    "工程师模板中要求立即调用工具", prompt)
                self.assertIn(
                    "needs_reconciliation的指令，在本次确认拍均不适用", prompt)
                self.assertIn(
                    "completed 必须按工程师上下文精确生成：仅当 intent.status 为 verified 时，"
                    "原样复制 intent.evidence_refs；其他状态必须输出空数组 []。",
                    prompt,
                )
                self.assertIn(
                    "不得回复拒绝、确认缺失或needs_reconciliation", prompt)
                self.assertIn("禁止调用工具", prompt)
                self.assertIn("只能是一个JSON对象", prompt)
                start_messages = runtime_factory.call_args.kwargs["start_messages"]
                self.assertEqual(
                    start_messages[0]["content"],
                    "按系统消息确认协议输出唯一 JSON。",
                )
                self.assertTrue(bridge._confirming_handoff)
                self.assertEqual(adapter._tool_specs, {})
                session._restore_runtime_tool_specs()
                self.assertEqual(adapter._tool_specs, original_tools)
            finally:
                session.close()

    def test_confirmation_prompt_overrides_engineer_profile_template(self):
        profile = self._engineer_profile()
        registry = get_builtin_prompt_profile_registry()
        adapter = _FakeModel()
        adapter.model = profile.model_id

        class _RecordingSession:
            session_id = "session-confirmation-profile"
            messages = [{"role": "user", "content": "GLOBAL GOAL"}]
            store = None
            lock = threading.RLock()
            active_run_id = ""
            prompt_profile_resolver = registry.resolve

            def __init__(self):
                self.adapter = adapter
                self.runtime_messages = None
                self.runtime_kwargs = None

            def _runtime(self, messages, **kwargs):
                self.runtime_messages = list(messages)
                self.runtime_kwargs = dict(kwargs)
                return type(
                    "Runtime", (), {"run_id": "run-profile-confirmation"},
                )()

        session = _RecordingSession()
        bundle = self._bundle_with_pending_handoff(
            prompt_profile=profile)
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=bundle,
        )
        runtime = bridge.build_runtime(
            engineer_context='{"task_id":"task-web"}',
            handoff_confirmation_required=True,
        )
        template = registry.resolve(profile)
        original_template_sha256 = profile.template_sha256
        self.assertEqual(runtime.run_id, "run-profile-confirmation")
        self.assertEqual(len(session.runtime_messages), 1)
        system_message = session.runtime_messages[0]
        self.assertEqual(system_message["role"], "system")
        system_content = system_message["content"]
        self.assertTrue(system_content.startswith(template + "\n"))
        profile_index = system_content.index(template)
        future_idx = system_content.index("接管成功后才执行的工程师档案。")
        boundary_idx = system_content.index(
            "工程师当前闭环，仅执行授权切片，不扩展目标。")
        context_idx = system_content.index('{"task_id":"task-web"}')
        protocol_header = (
            "接管确认协议（最高优先级，本节是本轮system消息中最后"
            "且优先级最高的当前动作指令）。"
        )
        protocol_idx = system_content.index(protocol_header)
        self.assertEqual(profile_index, 0)
        self.assertLess(
            profile_index,
            future_idx,
        )
        self.assertLess(
            future_idx,
            boundary_idx,
        )
        self.assertLess(
            boundary_idx,
            context_idx,
        )
        self.assertLess(
            context_idx,
            protocol_idx,
        )
        self.assertTrue(
            system_content.endswith("不要输出Markdown代码围栏或额外说明。")
        )
        self.assertEqual(registry.resolve(profile), template)
        self.assertEqual(profile.template_sha256, original_template_sha256)
        protocol = system_content[protocol_idx:]
        fields = ", ".join(HandoffConfirmation.model_response_fields())
        self.assertIn(
            f"顶层字段必须精确为：{fields}。",
            protocol,
        )
        self.assertIn(
            "completed 必须按工程师上下文精确生成：仅当 intent.status 为 verified 时，"
            "原样复制 intent.evidence_refs；其他状态必须输出空数组 []。"
            "rubric_versions 必须按 acceptance_rubric 的现有顺序"
            "（已按 rubric_id 排序），逐项原样复制 rubric_id 与 rubric_version。",
            protocol,
        )
        start_messages = session.runtime_kwargs["start_messages"]
        self.assertEqual(len(start_messages), 1)
        self.assertEqual(start_messages[0]["role"], "user")
        prompt = start_messages[0]["content"]
        self.assertEqual(prompt, "按系统消息确认协议输出唯一 JSON。")
        self.assertTrue(protocol.startswith(protocol_header))
        self.assertIn(
            "本确认协议覆盖上方工程师Prompt profile及任何工程师执行指令。",
            protocol,
        )
        self.assertIn(
            "上方工程师Prompt profile是接管成功后才执行的工程师档案，"
            "仅供接管成功后使用，在本次确认拍不构成当前执行指令。",
            protocol,
        )
        self.assertIn(
            "工程师模板中要求立即调用工具、先执行任务、执行最小工具动作，"
            "或在工具或授权不明确时返回needs_reconciliation的指令，"
            "在本次确认拍均不适用。",
            protocol,
        )
        self.assertIn(
            "不得回复拒绝、确认缺失或needs_reconciliation。",
            protocol,
        )
        self.assertIn(
            "最终回复必须且只能是一个JSON对象",
            protocol,
        )
        self.assertTrue(bridge._confirming_handoff)
        self.assertIs(
            session.runtime_kwargs["engineer_envelope"],
            bundle.engineer_envelope,
        )

    def test_confirmation_runtime_rejects_missing_envelope_and_non_boolean(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            try:
                with self.assertRaisesRegex(ValueError, "engineer envelope"):
                    session._runtime([], confirmation_only=True)
                with self.assertRaisesRegex(TypeError, "must be boolean"):
                    session._runtime(
                        [], engineer_envelope=bundle.engineer_envelope,
                        confirmation_only=1,
                    )
            finally:
                session.close()

    def test_completed_model_json_confirms_only_the_current_engineer_contract(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                expected = HandoffConfirmation.for_contract(
                    bundle.context_handoff, bundle.intent_slice,
                    bundle.engineer_envelope,
                )
                bridge.build_runtime(
                    engineer_context=json.dumps({
                        "task_id": bundle.engineer_envelope.task_id,
                    }),
                    handoff_confirmation_required=True,
                )
                result = RunResult(
                    status=RunStatus.COMPLETED,
                    messages=[{
                        "role": "assistant",
                        "content": json.dumps(
                            expected.to_model_payload(), ensure_ascii=False),
                    }],
                    turns=1, tool_calls=(), tool_results=(),
                )
                decision = bridge.handle_result(result)
                self.assertFalse(decision.stop)
                self.assertEqual(decision.status, "running")
                self.assertEqual(decision.phase, "takeover_confirmed")
                self.assertEqual(decision.reason, "handoff_confirmed")
                self.assertIsNotNone(decision.handoff_confirmation)
                self.assertTrue(
                    decision.handoff_confirmation.same_contract(expected))
                next_runtime = bridge.build_runtime(
                    engineer_context=json.dumps({
                        "task_id": bundle.engineer_envelope.task_id,
                    }),
                    handoff_confirmation_required=False,
                )
                self.assertEqual(next_runtime.max_turns, 0)
                self.assertEqual(
                    set(next_runtime.tool_specs), {"read_file"})
                self.assertFalse(bridge._confirming_handoff)
            finally:
                session.close()

    def test_confirmation_handoff_preserves_original_tool_restore_through_cleanup(self):
        with TemporaryDirectory() as tmp:
            adapter = _ToolBindingFakeModel()
            original_tools = dict(adapter._tool_specs)
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            engine_context = json.dumps({
                "task_id": bundle.engineer_envelope.task_id,
            })
            try:
                bridge.build_runtime(
                    engineer_context=engine_context,
                    handoff_confirmation_required=True,
                )
                self.assertEqual(adapter._tool_specs, {})
                binding = session._active_runtime_tool_restore
                self.assertIsNotNone(binding)
                self.assertIs(binding[0], adapter)
                self.assertEqual(binding[1], original_tools)

                expected = HandoffConfirmation.for_contract(
                    bundle.context_handoff, bundle.intent_slice,
                    bundle.engineer_envelope,
                )
                decision = bridge.handle_result(RunResult(
                    status=RunStatus.COMPLETED,
                    messages=[{
                        "role": "assistant",
                        "content": json.dumps(
                            expected.to_model_payload(), ensure_ascii=False),
                    }],
                    turns=1, tool_calls=(), tool_results=(),
                ))
                self.assertEqual(decision.reason, "handoff_confirmed")

                execution_runtime = bridge.build_runtime(
                    engineer_context=engine_context,
                    handoff_confirmation_required=False,
                )
                self.assertEqual(
                    set(execution_runtime.tool_specs), {"read_file"})
                self.assertEqual(
                    set(adapter._tool_specs), {"read_file"})
                binding = session._active_runtime_tool_restore
                self.assertIsNotNone(binding)
                self.assertIs(binding[0], adapter)
                self.assertEqual(binding[1], original_tools)

                session._restore_runtime_tool_specs()
                self.assertEqual(adapter._tool_specs, original_tools)
                self.assertIsNone(session._active_runtime_tool_restore)
                self.assertEqual(
                    adapter.tool_spec_history,
                    [{}, {"read_file": WEB_TOOL_SPECS["read_file"]},
                     original_tools],
                )
            finally:
                session._restore_runtime_tool_specs()
                session.close()

    def test_confirmation_response_records_run_usage_and_finished_event(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                confirmation_runtime = bridge.build_runtime(
                    engineer_context=json.dumps({
                        "task_id": bundle.engineer_envelope.task_id,
                    }),
                    handoff_confirmation_required=True,
                )
                expected = HandoffConfirmation.for_contract(
                    bundle.context_handoff, bundle.intent_slice,
                    bundle.engineer_envelope,
                )
                messages = [{
                    "role": "assistant",
                    "content": json.dumps(
                        expected.to_model_payload(), ensure_ascii=False),
                }]
                bridge._started_at = 100.0
                result = RunResult(
                    status=RunStatus.COMPLETED,
                    messages=messages,
                    turns=1, tool_calls=(), tool_results=(),
                    run_id=confirmation_runtime.run_id,
                    input_tokens=123, output_tokens=45,
                    accounted_model_tokens=168,
                    max_model_tokens=1000, usage_complete=True,
                )
                fake_time = SimpleNamespace(
                    monotonic=lambda: 100.25,
                    time=lambda: 1700000000.5,
                )
                with patch(
                        "harness.tools.web_chat.goal_bridge.time",
                        fake_time):
                    decision = bridge.handle_result(result)

                self.assertFalse(decision.stop)
                self.assertEqual(decision.reason, "handoff_confirmed")
                self.assertFalse(bridge._confirming_handoff)
                self.assertIs(session.messages, messages)
                self.assertEqual(session.status, "completed")
                self.assertEqual(session._run_input_tokens, 123)
                self.assertEqual(session._run_output_tokens, 45)
                self.assertEqual(session.last_run, {
                    "status": "completed",
                    "run_id": confirmation_runtime.run_id,
                    "seconds": 0.25,
                    "input_tokens": 123,
                    "output_tokens": 45,
                    "accounted_model_tokens": 168,
                    "max_model_tokens": 1000,
                    "usage_complete": True,
                    "classification": "",
                    "route_action": "",
                    "finished_at": 1700000000.5,
                })
                finished = [
                    event for event in session.hub.snapshot()
                    if event.get("kind") == "run_finished"
                    and event.get("run_id") == confirmation_runtime.run_id
                ]
                self.assertEqual(len(finished), 1)
                event = finished[0]
                self.assertEqual(event["status"], "completed")
                self.assertEqual(event["turns"], 1)
                self.assertEqual(event["input_tokens"], 123)
                self.assertEqual(event["output_tokens"], 45)
                self.assertEqual(event["seconds"], 0.25)
                self.assertEqual(event["goal_id"], "goal-web")
            finally:
                session.close()

    def test_confirmation_response_rejects_prose_fences_extra_text_and_truncation(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                expected = HandoffConfirmation.for_contract(
                    bundle.context_handoff, bundle.intent_slice,
                    bundle.engineer_envelope,
                )
                encoded = json.dumps(
                    expected.to_model_payload(), ensure_ascii=False)
                invalid = {
                    "natural_language": "我已确认目标、范围和验收标准。",
                    "markdown_fence": "```json\n" + encoded + "\n```",
                    "leading_prose": "确认如下：" + encoded,
                    "trailing_prose": encoded + "\n以上。",
                    "truncated_json": encoded[:-12],
                }
                engine_context = json.dumps({
                    "task_id": bundle.engineer_envelope.task_id,
                })
                for name, response in invalid.items():
                    with self.subTest(name=name):
                        bridge.build_runtime(
                            engineer_context=engine_context,
                            handoff_confirmation_required=True,
                        )
                        decision = bridge.handle_result(RunResult(
                            status=RunStatus.COMPLETED,
                            messages=[{
                                "role": "assistant", "content": response,
                            }],
                            turns=1, tool_calls=(), tool_results=(),
                        ))
                        self.assertTrue(decision.stop)
                        self.assertEqual(decision.status, "needs_reconciliation")
                        self.assertEqual(decision.phase, "context_handoff")
                        self.assertEqual(
                            decision.reason, "handoff_confirmation_invalid")
                        self.assertEqual(
                            decision.failure_classification, "FORMAT_ERROR")
                        self.assertIsNone(decision.handoff_confirmation)
            finally:
                session.close()

    def test_confirmation_json_cannot_change_objective_scope_rubric_or_evidence(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                expected = HandoffConfirmation.for_contract(
                    bundle.context_handoff, bundle.intent_slice,
                    bundle.engineer_envelope,
                )
                base = expected.to_model_payload()
                mutations = {
                    "objective": lambda value: value.__setitem__(
                        "objective", "expanded objective"),
                    "authorization_scope": lambda value: value.__setitem__(
                        "authorization_scope", ["workspace/unauthorized.txt"]),
                    "rubric_version": lambda value: value[
                        "rubric_versions"][0].__setitem__("rubric_version", 2),
                    "completed_evidence": lambda value: value.__setitem__(
                        "completed", []),
                }
                engine_context = json.dumps({
                    "task_id": bundle.engineer_envelope.task_id,
                })
                for name, mutate in mutations.items():
                    with self.subTest(name=name):
                        payload = json.loads(json.dumps(base, ensure_ascii=False))
                        mutate(payload)
                        bridge.build_runtime(
                            engineer_context=engine_context,
                            handoff_confirmation_required=True,
                        )
                        decision = bridge.handle_result(RunResult(
                            status=RunStatus.COMPLETED,
                            messages=[{
                                "role": "assistant",
                                "content": json.dumps(payload, ensure_ascii=False),
                            }],
                            turns=1, tool_calls=(), tool_results=(),
                        ))
                        self.assertTrue(decision.stop)
                        self.assertEqual(decision.status, "needs_reconciliation")
                        self.assertEqual(
                            decision.reason,
                            "handoff_confirmation_contract_mismatch",
                        )
                        self.assertEqual(
                            decision.failure_classification, "FORMAT_ERROR")
                        self.assertIsNone(decision.handoff_confirmation)
            finally:
                session.close()

    def test_confirmation_response_with_tool_activity_fails_closed(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                expected = HandoffConfirmation.for_contract(
                    bundle.context_handoff, bundle.intent_slice,
                    bundle.engineer_envelope,
                )
                bridge.build_runtime(
                    engineer_context=json.dumps({
                        "task_id": bundle.engineer_envelope.task_id,
                    }),
                    handoff_confirmation_required=True,
                )
                decision = bridge.handle_result(RunResult(
                    status=RunStatus.COMPLETED,
                    messages=[{
                        "role": "assistant",
                        "content": json.dumps(
                            expected.to_model_payload(), ensure_ascii=False),
                    }],
                    turns=1,
                    tool_calls=(ToolCall("call-1", "read_file", {}),),
                    tool_results=(),
                ))
                self.assertTrue(decision.stop)
                self.assertEqual(decision.status, "needs_reconciliation")
                self.assertEqual(
                    decision.reason, "handoff_confirmation_tools_forbidden")
                self.assertEqual(
                    decision.failure_classification, "FORMAT_ERROR")
                self.assertIsNone(decision.handoff_confirmation)
            finally:
                session.close()

    def test_confirmation_parser_does_not_fall_back_past_latest_assistant_block(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                expected = HandoffConfirmation.for_contract(
                    bundle.context_handoff, bundle.intent_slice,
                    bundle.engineer_envelope,
                )
                bridge.build_runtime(
                    engineer_context=json.dumps({
                        "task_id": bundle.engineer_envelope.task_id,
                    }),
                    handoff_confirmation_required=True,
                )
                decision = bridge.handle_result(RunResult(
                    status=RunStatus.COMPLETED,
                    messages=[
                        {
                            "role": "assistant",
                            "content": json.dumps(
                                expected.to_model_payload(),
                                ensure_ascii=False),
                        },
                        {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "确认如下"},
                                {
                                    "type": "tool_use",
                                    "id": "tool-1",
                                    "name": "read_file",
                                    "input": {"path": "workspace/a.txt"},
                                },
                            ],
                        },
                    ],
                    turns=1, tool_calls=(), tool_results=(),
                ))
                self.assertTrue(decision.stop)
                self.assertEqual(
                    decision.reason, "handoff_confirmation_invalid")
                self.assertIsNone(decision.handoff_confirmation)
            finally:
                session.close()

    def test_failed_confirmation_runtime_build_does_not_arm_result_parser(self):
        class _FailingRuntimeSession:
            session_id = "failing-confirmation-session"
            messages = []
            store = None
            lock = threading.RLock()
            adapter = None
            active_run_id = ""

            def _runtime(self, messages, **kwargs):
                raise OSError("runtime construction failed")

        session = _FailingRuntimeSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=self._bundle_with_pending_handoff(),
        )
        with self.assertRaisesRegex(OSError, "runtime construction failed"):
            bridge.build_runtime(
                engineer_context="{}",
                handoff_confirmation_required=True,
            )
        self.assertFalse(bridge._confirming_handoff)

    def test_failed_confirmation_post_runtime_step_disarms_and_restores_tools(self):
        with TemporaryDirectory() as tmp:
            adapter = _ToolBindingFakeModel()
            original_tools = dict(adapter._tool_specs)
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            base_bundle = self._bundle_with_pending_handoff()
            handoff = replace(
                base_bundle.context_handoff,
                handoff_mode="provider_cache",
                cache_handle="opaque-cache-handle",
                provider_cache_binding_sha256="b" * 64,
                cached_input_tokens=10,
                uncached_input_tokens=10,
            )
            bundle = GoalContractBundle(
                base_bundle.intent_slice,
                base_bundle.engineer_envelope,
                handoff,
            )
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                with patch.object(
                        session, "_runtime",
                        wraps=session._runtime) as runtime_factory, \
                        patch.object(
                            bridge, "_provider_cache_matches_runtime",
                            side_effect=RuntimeError(
                                "provider cache check failed")):
                    with self.assertRaisesRegex(
                            RuntimeError, "provider cache check failed"):
                        bridge.build_runtime(
                            engineer_context=json.dumps({
                                "task_id": bundle.engineer_envelope.task_id,
                            }),
                            handoff_confirmation_required=True,
                        )
                self.assertEqual(runtime_factory.call_count, 1)
                self.assertFalse(bridge._confirming_handoff)
                self.assertEqual(adapter._tool_specs, original_tools)
                self.assertIsNone(session._active_runtime_tool_restore)
            finally:
                session._restore_runtime_tool_specs()
                session.close()

    def test_failed_subagent_bind_after_runtime_restores_tools(self):
        with TemporaryDirectory() as tmp:
            adapter = _ToolBindingFakeModel()
            original_tools = dict(adapter._tool_specs)
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            tracking = _TrackingSubagentBridge(fail_bind=True)
            session.subagent_bridge = tracking
            bundle = self._bundle_with_pending_handoff()
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            try:
                with patch.object(
                        session, "_runtime",
                        wraps=session._runtime) as runtime_factory:
                    with self.assertRaisesRegex(
                            RuntimeError, "subagent bind failed"):
                        bridge.build_runtime(
                            engineer_context=json.dumps({
                                "task_id": bundle.engineer_envelope.task_id,
                            }),
                            handoff_confirmation_required=False,
                        )
                self.assertEqual(runtime_factory.call_count, 1)
                self.assertEqual(len(tracking.bind_calls), 1)
                self.assertFalse(bridge._confirming_handoff)
                self.assertEqual(adapter._tool_specs, original_tools)
                self.assertIsNone(session._active_runtime_tool_restore)
            finally:
                session._restore_runtime_tool_specs()
                session.close()

    def test_resume_rejects_changed_engineer_prompt_profile(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            profile = self._engineer_profile()
            bundle = self._bundle(prompt_profile=profile)
            session.goal_contract_bundle = bundle
            try:
                changed = {**profile.to_dict(), "prompt_version": "tampered"}
                error = session._validate_resume_execution_identity({
                    "engineer_prompt_profile": changed,
                    "engineer_model": profile.model_id,
                })
                self.assertIn("engineer prompt profile", error)
            finally:
                session.close()

    def test_resume_rejects_changed_engineer_model(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            profile = self._engineer_profile()
            bundle = self._bundle(prompt_profile=profile)
            session.goal_contract_bundle = bundle
            try:
                error = session._validate_resume_execution_identity({
                    "engineer_prompt_profile": profile.to_dict(),
                    "engineer_model": "different-engineer-model",
                })
                self.assertIn("engineer model", error)
            finally:
                session.close()

    def test_resume_keeps_legacy_engineer_identity_without_profile(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                self.assertIsNone(
                    session._validate_resume_execution_identity({"budget": {}}))
            finally:
                session.close()

    def test_goal_replan_request_id_binds_task_and_generation(self):
        legacy = WebGoalTaskAdapter.request_id_for(
            "web-chat", "goal-web", 1, "task-parent")
        self.assertEqual(legacy, "web-goal-request:web-chat:goal-web")

        first = WebGoalTaskAdapter.request_id_for(
            "web-chat", "goal-web", 2, "task-child")
        same = WebGoalTaskAdapter.request_id_for(
            "web-chat", "goal-web", 2, "task-child")
        self.assertEqual(first, same)
        self.assertTrue(first.startswith("web-goal-request:g2:"))
        digest = first.rsplit(":", 1)[-1]
        self.assertEqual(len(digest), 64)
        self.assertTrue(all(char in "0123456789abcdef" for char in digest))

        variants = {
            WebGoalTaskAdapter.request_id_for(
                "other-session", "goal-web", 2, "task-child"),
            WebGoalTaskAdapter.request_id_for(
                "web-chat", "other-goal", 2, "task-child"),
            WebGoalTaskAdapter.request_id_for(
                "web-chat", "goal-web", 3, "task-child"),
            WebGoalTaskAdapter.request_id_for(
                "web-chat", "goal-web", 2, "task-other"),
        }
        self.assertEqual(len(variants), 4)
        self.assertNotIn(first, variants)
        with self.assertRaises(ValueError):
            WebGoalTaskAdapter.request_id_for(
                "web-chat", "goal-web", 0, "task-child")
        with self.assertRaisesRegex(ValueError, "128 characters"):
            WebGoalTaskAdapter.request_id_for(
                "s" * 110, "goal-web", 1, "task-child")

    def test_resume_rejects_missing_engineer_identity_for_bound_goal(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            profile = self._engineer_profile()
            session.goal_contract_bundle = self._bundle(prompt_profile=profile)
            session._goal = {"contract_bound": True}
            try:
                error = session._validate_resume_execution_identity({"budget": {}})
                self.assertIn("missing from persisted Goal execution", error)
            finally:
                session.close()

    def test_resume_rejects_changed_provider_source(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            session._provider_source = "svip"
            try:
                error = session._validate_resume_execution_identity({
                    "provider_source": "manual", "budget": {},
                })
                self.assertIn("provider source", error)
            finally:
                session.close()

    def test_resume_keeps_legacy_execution_without_provider_source(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            session._provider_source = "svip"
            try:
                self.assertIsNone(session._validate_resume_execution_identity({
                    "budget": {},
                }))
            finally:
                session.close()

    @staticmethod
    def _advisor_profile(model: str = "deepseek-v4.1-flash-1214") -> PromptProfile:
        profile = get_builtin_prompt_profile("model_prompt.deepseek.structured")
        if model != profile.model_id:
            raise AssertionError("the Web Goal advisor fixture requires DeepSeek")
        return profile

    @staticmethod
    def _engineer_profile() -> PromptProfile:
        return get_builtin_prompt_profile("model_prompt.astra.authorization_first")

    @staticmethod
    def _verifier_factory_registry(
            builds: list[int], calls: list[object], *,
            verifier_id: str = "tests.goal_factory_marker",
            evidence_ref: str = "verifier:content-marker-check",
    ) -> VerifierFactoryRegistry:
        factories = VerifierFactoryRegistry()

        def build():
            builds.append(1)

            def verify(result):
                calls.append(result)
                return {
                    "verified": True,
                    "evidence_refs": [evidence_ref],
                }

            return verify

        factories.register(
            verifier_id=verifier_id,
            version="1",
            evidence_refs=(evidence_ref,),
            factory=build,
        )
        return factories

    def _persist_approved_batch_proposal(self, session: ChatSession,
                                         bundles: tuple[GoalContractBundle, ...]) -> dict:
        bundle_set = GoalContractBundleSet(bundles)
        first = bundles[0]
        proposal = {
            "proposal_id": "proposal-batch",
            "session_id": session.session_id,
            "goal_id": first.engineer_envelope.goal_id,
            "generation": first.engineer_envelope.generation,
            "task_id": first.engineer_envelope.task_id,
            "intent_hash": first.intent_hash,
            "envelope_hash": first.envelope_hash,
            "handoff_id": first.handoff_id,
            "response_sha256": "c" * 64,
            "status": "approved",
            "bundles": [bundle.to_dict() for bundle in bundles],
            "bundle_set_hash": bundle_set.bundle_set_hash,
        }
        session._goal_proposal = proposal
        session.goal_contract_bundle = first
        session.goal_contract_bundle_set = bundle_set
        session._goal = {
            "goal_id": proposal["goal_id"],
            "objective": first.intent_slice.objective,
            "acceptance": first.intent_slice.acceptance,
            "generation": proposal["generation"],
            "phase": "run",
            "next_action": "await_model",
            "beat_count": 0,
            "checkpoint_ref": "",
            "evidence_refs": [],
            "reason": "",
            "failure_classification": "",
            "can_resume": False,
            "task_id": "",
            "task_status": "",
            "task_generation": None,
            "contract_bound": True,
            "intent_hash": first.intent_hash,
            "envelope_hash": first.envelope_hash,
            "handoff_id": first.handoff_id,
            "status": "running",
        }
        with session.lock:
            self.assertTrue(session._persist_goal_locked())
        return proposal

    def _persist_parent_goal_projection(
            self, session: ChatSession, bundle: GoalContractBundle, *,
            status: str, phase: str, next_action: str, reason: str,
            revision: int = 4,
            last_grade: BinaryGrade | None = None,
            evidence_refs: tuple[str, ...] = ()) -> str:
        parent_task_id = bundle.engineer_envelope.task_id
        task_status = {
            "running": "running",
            "paused": "running",
            "needs_reconciliation": "needs_reconciliation",
            "completed": "completed",
            "failed": "failed",
            "cancelled": "cancelled",
            "budget_exhausted": "failed",
        }.get(status, "running")
        state = GoalState(
            status=status,
            goal_id=bundle.intent_slice.parent_goal_id,
            objective=bundle.intent_slice.objective,
            acceptance=bundle.intent_slice.acceptance,
            phase=phase,
            next_action=next_action,
            beat_count=2,
            progress_revision=1,
            stagnation_count=0,
            failure_count=0,
            evidence_refs=evidence_refs,
            checkpoint_ref="cp-parent",
            reason=reason,
            failure_classification="",
            revision=revision,
            intent_hash=bundle.intent_hash,
            envelope_hash=bundle.envelope_hash,
            handoff_id=bundle.handoff_id,
            context_handoff=bundle.context_handoff,
            handoff_confirmed=False,
            task_id=parent_task_id,
            task_generation=1,
            last_grade=last_grade,
        )
        parent_request_id = WebGoalTaskAdapter.request_id_for(
            session.session_id, state.goal_id,
            bundle.intent_slice.generation, parent_task_id)
        existing = session.store.get_task(parent_task_id)
        if existing is None:
            session.store.create_task_with_goal_snapshot(
                session.session_id, parent_task_id, parent_request_id,
                {"max_tokens": 4096, "max_beats": 8}, state.to_dict(),
                status=task_status, checkpoint_ref="cp-parent")
        else:
            committed = session.store.commit_task_turn_with_goal_snapshot(
                parent_task_id, 1, task_status, "cp-parent", state.to_dict())
            self.assertTrue(committed)
        (session.journal_dir / "goal-state.json").write_text(
            json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
        web_status = ("budget_exceeded" if status == "budget_exhausted"
                      else status)
        with session.lock:
            goal_update = dict(
                objective=state.objective,
                acceptance=state.acceptance,
                status=web_status,
                phase=phase,
                next_action=next_action,
                beat_count=state.beat_count,
                generation=bundle.intent_slice.generation,
                checkpoint_ref=state.checkpoint_ref,
                evidence_refs=list(state.evidence_refs),
                reason=reason,
                failure_classification="",
                can_resume=status not in {
                    "running", "completed", "failed", "cancelled"},
                task_id=parent_task_id,
                task_status=task_status,
                task_generation=1,
                run_id="parent-run",
                contract_bound=True,
                intent_hash=bundle.intent_hash,
                envelope_hash=bundle.envelope_hash,
                handoff_id=bundle.handoff_id,
            )
            if last_grade is not None:
                goal_update["last_grade"] = last_grade.to_dict()
            session._goal.update(**goal_update)
            self.assertTrue(session._persist_goal_locked())
        return parent_task_id

    def _assert_parent_goal_failure_projection(
            self, session: ChatSession, parent_task_id: str, *,
            status: str, phase: str, next_action: str,
            classification: str, task_status: str) -> None:
        web_status = ("budget_exceeded" if status == "budget_exhausted"
                      else status)
        goal = session.goal_snapshot()["goal"]
        self.assertEqual(goal["status"], web_status)
        self.assertEqual(goal["phase"], phase)
        self.assertEqual(goal["next_action"], next_action)
        self.assertEqual(goal["failure_classification"], classification)
        self.assertTrue(goal["can_resume"])
        self.assertEqual(goal["task_status"], task_status)
        persisted = json.loads(
            session._goal_path().read_text(encoding="utf-8"))
        self.assertEqual(persisted["goal"]["status"], web_status)
        self.assertEqual(persisted["goal"]["phase"], phase)
        self.assertEqual(persisted["goal"]["next_action"], next_action)
        self.assertEqual(
            persisted["goal"]["failure_classification"], classification)
        durable = GoalState.from_dict(json.loads(
            (session.journal_dir / "goal-state.json").read_text(
                encoding="utf-8")))
        self.assertEqual(durable.status, status)
        self.assertEqual(durable.phase, phase)
        self.assertEqual(durable.next_action, next_action)
        self.assertEqual(durable.failure_classification, classification)
        self.assertGreater(durable.revision, 4)
        snapshot = session.store.get_goal_snapshot(parent_task_id)
        self.assertIsNotNone(snapshot)
        snapshot_state = GoalState.from_dict(snapshot["state"])
        self.assertEqual(snapshot_state.status, status)
        self.assertEqual(snapshot_state.phase, phase)
        self.assertEqual(snapshot_state.next_action, next_action)
        self.assertEqual(
            snapshot_state.failure_classification, classification)
        self.assertEqual(snapshot_state.revision, durable.revision)
        self.assertEqual(snapshot["revision"], durable.revision)
        task = session.store.get_task(parent_task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task["status"], task_status)

    def _start_batch_for_goal_projection(
            self, session: ChatSession, bundle: GoalContractBundle,
            proposal: dict) -> tuple[_ReconcileBridge, str, str]:
        bridge = _ReconcileBridge(parent_run_id="parent-run")
        bridge.finish_run = lambda: None
        session.subagent_bridge = bridge
        session.busy = True
        session.active_run_id = "parent-run"
        started = session.goal_action({
            "action": "start_engineer_batch",
            "proposal_id": proposal["proposal_id"],
            "bundle_set_hash": proposal["bundle_set_hash"],
            "task_ids": [bundle.engineer_envelope.task_id],
        })
        self.assertTrue(started["ok"])
        return (
            bridge,
            started["batch_id"],
            started["children"][0]["child_id"],
        )

    def _parent_goal_projection_fixture(
            self, tmp: str, *, task_id: str, busy: bool = False,
            parent_status: str = "paused",
            parent_phase: str = "verification",
            parent_next_action: str = "verify",
    ) -> tuple[ChatSession, GoalContractBundle, _ReconcileBridge, dict,
               str, str, str]:
        profile = self._engineer_profile()
        bundle = self._bundle(task_id, profile)
        session = ChatSession(
            Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
        proposal = self._persist_approved_batch_proposal(session, (bundle,))
        bridge, batch_id, child_id = self._start_batch_for_goal_projection(
            session, bundle, proposal)
        parent_task_id = self._persist_parent_goal_projection(
            session, bundle,
            status=parent_status,
            phase=parent_phase,
            next_action=parent_next_action,
            reason="awaiting_engineer_batch",
        )
        with session.lock:
            session.busy = busy
            session.active_run_id = "parent-run" if busy else ""
        return (
            session, bundle, bridge, proposal, batch_id,
            parent_task_id, child_id,
        )

    def _two_batch_goal_projection_fixture(
            self, tmp: str, *, task_id: str,
    ) -> tuple[ChatSession, GoalContractBundle, _ReconcileBridge, dict,
               tuple[str, str], tuple[str, str], str]:
        profile = self._engineer_profile()
        bundles = (
            self._bundle(
                f"{task_id}-a", profile, intent_id="intent-a",
                step_id="step-a", path="workspace/a.txt"),
            self._bundle(
                f"{task_id}-b", profile, intent_id="intent-b",
                step_id="step-b", path="workspace/b.txt"),
        )
        session = ChatSession(
            Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
        proposal = self._persist_approved_batch_proposal(session, bundles)
        first_bridge = _NamedReconcileBridge(child_id="child-a")
        second_bridge = _NamedReconcileBridge(child_id="child-b")
        first_bridge.finish_run = lambda: None
        second_bridge.finish_run = lambda: None
        with patch.object(session, "_start_engineer_batch_monitor"):
            with session.lock:
                session.subagent_bridge = first_bridge
                session.busy = True
                session.active_run_id = "parent-run"
            first = session.goal_action({
                "action": "start_engineer_batch",
                "proposal_id": proposal["proposal_id"],
                "bundle_set_hash": proposal["bundle_set_hash"],
                "task_ids": [bundles[0].engineer_envelope.task_id],
            })
            self.assertTrue(first["ok"])
            with session.lock:
                session.subagent_bridge = second_bridge
            second = session.goal_action({
                "action": "start_engineer_batch",
                "proposal_id": proposal["proposal_id"],
                "bundle_set_hash": proposal["bundle_set_hash"],
                "task_ids": [bundles[1].engineer_envelope.task_id],
            })
            self.assertTrue(second["ok"])
        parent_task_id = self._persist_parent_goal_projection(
            session, bundles[0],
            status="paused", phase="verification",
            next_action="verify", reason="awaiting_engineer_batch",
        )
        with session.lock:
            session.busy = False
            session.active_run_id = ""
        return (
            session, bundles[0], second_bridge, proposal,
            (first["batch_id"], first["children"][0]["child_id"]),
            (second["batch_id"], second["children"][0]["child_id"]),
            parent_task_id,
        )

    def _two_child_parent_goal_fixture(
            self, tmp: str, *, task_id: str,
    ) -> tuple[ChatSession, tuple[GoalContractBundle, GoalContractBundle],
               str, dict[str, str], str]:
        profile = self._engineer_profile()
        bundles = (
            self._bundle(
                f"{task_id}-a", profile, intent_id=f"{task_id}-intent-a",
                step_id=f"{task_id}-step-a", path="workspace/a.txt"),
            self._bundle(
                f"{task_id}-b", profile, intent_id=f"{task_id}-intent-b",
                step_id=f"{task_id}-step-b", path="workspace/b.txt"),
        )
        session = ChatSession(
            Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
        proposal = self._persist_approved_batch_proposal(session, bundles)
        bridge = _ReconcileBridge(parent_run_id="parent-run")
        bridge.finish_run = lambda: None
        session.subagent_bridge = bridge
        session.busy = True
        session.active_run_id = "parent-run"
        started = session.goal_action({
            "action": "start_engineer_batch",
            "proposal_id": proposal["proposal_id"],
            "bundle_set_hash": proposal["bundle_set_hash"],
            "task_ids": [
                bundle.engineer_envelope.task_id for bundle in bundles
            ],
        })
        self.assertTrue(started["ok"], started)
        child_by_task = {
            child["task_id"]: child["child_id"]
            for child in started["children"]
        }
        parent_task_id = self._persist_parent_goal_projection(
            session, bundles[0],
            status="paused", phase="verification",
            next_action="verify", reason="awaiting_engineer_batch",
        )
        with session.lock:
            session.busy = False
            session.active_run_id = ""
        return (
            session, bundles, started["batch_id"], child_by_task,
            parent_task_id,
        )

    @staticmethod
    def _multi_bundle_grade(
            bundle: GoalContractBundle, evidence_ref: str) -> BinaryGrade:
        return BinaryGrade.from_envelope(
            bundle.engineer_envelope,
            (BinaryScore("exists", 1, (evidence_ref,)),),
            "automated_check",
        )

    def _multi_bundle_adapter_fixture(
            self, tmp: str, *,
            sibling_required: tuple[str, str] = (
                "bundle-evidence-1", "bundle-evidence-2",
            ),
            parent_required: tuple[str, ...] = ("tool_success",),
    ) -> tuple[
        _GoalRoutingSession,
        tuple[GoalContractBundle, GoalContractBundle, GoalContractBundle],
        GoalContractBundleSet,
        WebGoalTaskAdapter,
        RunResult,
        list[dict[str, Any]],
        dict[str, Any],
    ]:
        parent = self._bundle(
            "multi-bundle-parent",
            step_id="multi-step-parent",
            path="workspace/parent.txt",
            intent_id="multi-intent-parent",
            required_evidence=parent_required,
        )
        siblings = tuple(
            self._bundle(
                f"multi-bundle-sibling-{index}",
                step_id=f"multi-step-{index}",
                path=f"workspace/sibling-{index}.txt",
                intent_id=f"multi-intent-{index}",
                required_evidence=(required,),
            )
            for index, required in enumerate(sibling_required, start=1)
        )
        bundles = (parent, *siblings)
        bundle_set = GoalContractBundleSet(bundles)
        children = []
        for index, bundle in enumerate(siblings, start=1):
            grade = self._multi_bundle_grade(
                bundle, sibling_required[index - 1])
            receipt = EngineerReceipt.issue(
                batch_id="multi-bundle-siblings",
                child_id=f"sibling-child-{index}",
                envelope=bundle.engineer_envelope,
                status="completed",
                grade=grade,
            )
            children.append({
                "child_id": receipt.child_id,
                "task_id": receipt.task_id,
                "generation": receipt.generation,
                "envelope_hash": receipt.envelope_hash,
                "status": receipt.status,
                "receipt_hash": receipt.receipt_hash,
                "receipt_authority": receipt.authority,
                "grade": grade.to_dict(),
            })
        batch = {
            "batch_id": "multi-bundle-siblings",
            "session_id": "goal-routing-session",
            "goal_id": "goal-web",
            "proposal_id": "proposal-batch",
            "status": "completed",
            "bundle_set_hash": bundle_set.bundle_set_hash,
            "task_ids": [
                bundle.engineer_envelope.task_id for bundle in siblings
            ],
            "children": children,
        }
        batches = [batch]
        session = _GoalRoutingSession()
        session.workspace = Path(tmp)
        session._runtime_tool_specs = {"read_file": WEB_TOOL_SPECS["read_file"]}
        session._goal_proposal = {
            "status": "approved",
            "proposal_id": "proposal-batch",
            "session_id": "goal-routing-session",
            "goal_id": "goal-web",
            "bundle_set_hash": bundle_set.bundle_set_hash,
            "bundles": [bundle.to_dict() for bundle in bundles],
        }
        session.goal_contract_bundle_set = bundle_set
        session.store = SimpleNamespace(
            list_engineer_batches=lambda _session_id: batches)
        adapter = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="multi bundle prompt",
            contract_bundle=parent,
        )
        call = ToolCall(
            "call-parent", "read_file", {"path": "workspace/parent.txt"},
        )
        result = RunResult(
            status=RunStatus.COMPLETED,
            messages=[{"role": "assistant", "content": "parent finished"}],
            turns=1,
            tool_calls=(call,),
            tool_results=(ToolResult(
                call_id="call-parent", name="read_file",
                output="parent tool output",
            ),),
            run_id="run-multi-parent",
        )
        return session, bundles, bundle_set, adapter, result, batches, batch

    def _multi_bundle_capability_fixture(
            self, session: ChatSession, *, task_prefix: str,
    ) -> tuple[
        GoalContractBundle, GoalContractBundle, dict[str, Any],
    ]:
        profile = self._engineer_profile()
        parent = self._bundle(
            f"{task_prefix}-parent", profile,
            step_id=f"{task_prefix}-parent-step",
            path=f"workspace/{task_prefix}-parent.txt",
            intent_id=f"{task_prefix}-parent-intent",
        )
        sibling = self._bundle(
            f"{task_prefix}-sibling", profile,
            step_id=f"{task_prefix}-sibling-step",
            path=f"workspace/{task_prefix}-sibling.txt",
            intent_id=f"{task_prefix}-sibling-intent",
            required_evidence=("verifier:content-marker-check",),
        )
        proposal = self._persist_approved_batch_proposal(
            session, (parent, sibling))
        return parent, sibling, proposal

    def _persist_completed_multi_bundle_batch(
            self, session: ChatSession,
            bundles: tuple[GoalContractBundle, ...],
            proposal: Mapping[str, Any], batch_id: str,
    ) -> dict[str, Any]:
        profile = self._engineer_profile()
        session.store.create_engineer_batch(
            session.session_id, batch_id,
            bundles[0].engineer_envelope.goal_id,
            "parent-run", proposal["proposal_id"],
            GoalContractBundleSet(bundles).bundle_set_hash,
            [bundle.engineer_envelope.task_id for bundle in bundles],
            status="starting",
        )
        running_children = []
        receipts = []
        reconciled_children = []
        for index, bundle in enumerate(bundles):
            envelope = bundle.engineer_envelope
            child_id = f"multi-child-{index}"
            running_children.append({
                "child_id": child_id,
                "task_id": envelope.task_id,
                "generation": envelope.generation,
                "envelope_hash": envelope.envelope_hash,
                "prompt_profile_id": profile.prompt_id,
                "prompt_profile_version": profile.prompt_version,
                "prompt_profile_model_id": profile.model_id,
                "prompt_profile_template_sha256": profile.template_sha256,
                "status": "running",
            })
            grade = self._multi_bundle_grade(
                bundle, envelope.required_evidence[0])
            receipt = EngineerReceipt.issue(
                batch_id=batch_id, child_id=child_id,
                envelope=envelope, status="completed", grade=grade,
            )
            receipts.append(receipt)
            reconciled_children.append({
                "child_id": child_id,
                "status": "completed",
                "generation": envelope.generation,
                "receipt_hash": receipt.receipt_hash,
                "receipt_authority": receipt.authority,
                "grade": receipt.grade.to_dict(),
            })
        session.store.update_engineer_batch(
            session.session_id, batch_id, "running",
            children=running_children, expected_status="starting")
        reconciled = session.store.reconcile_engineer_batch(
            session.session_id, batch_id,
            children=reconciled_children,
            expected_status="running",
            evidence_allowlist={
                receipt.child_id: receipt.evidence_refs
                for receipt in receipts
            },
            rubric_hashes={
                receipt.child_id: _rubric_hash(bundle.engineer_envelope)
                for receipt, bundle in zip(receipts, bundles)
            },
            expected_generations={
                receipt.child_id: receipt.generation
                for receipt in receipts
            },
        )
        self.assertEqual(reconciled["status"], "completed")
        return reconciled

    def _completed_multi_bundle_goal_fixture(
            self, tmp: str) -> tuple[ChatSession, str, BinaryGrade]:
        profile = self._engineer_profile()
        parent = self._bundle(
            "completed-commit-parent", profile,
            step_id="completed-commit-parent-step",
            path="workspace/completed-commit-parent.txt",
            intent_id="completed-commit-parent-intent",
            required_evidence=("tool_success",),
        )
        siblings = tuple(
            self._bundle(
                f"completed-commit-sibling-{index}", profile,
                step_id=f"completed-commit-step-{index}",
                path=f"workspace/completed-commit-sibling-{index}.txt",
                intent_id=f"completed-commit-intent-{index}",
                required_evidence=(f"bundle-evidence-{index}",),
            )
            for index in (1, 2)
        )
        bundles = (parent, *siblings)
        session = ChatSession(
            Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
        proposal = self._persist_approved_batch_proposal(session, bundles)
        parent_grade = self._multi_bundle_grade(parent, "tool_success")
        parent_task_id = self._persist_parent_goal_projection(
            session, parent,
            status="paused", phase="verification",
            next_action="verify", reason="awaiting_engineer_batch",
            last_grade=parent_grade,
            evidence_refs=parent_grade.evidence_refs,
        )
        self._persist_completed_multi_bundle_batch(
            session, bundles, proposal, "completed-commit-batch")
        return session, parent_task_id, parent_grade

    @staticmethod
    def _parent_goal_projection_snapshot(
            session: ChatSession, parent_task_id: str) -> dict[str, Any]:
        durable = json.loads(
            (session.journal_dir / "goal-state.json").read_text(
                encoding="utf-8"))
        snapshot = session.store.get_goal_snapshot(parent_task_id)
        task = session.store.get_task(parent_task_id)
        return {
            "goal": dict(session._goal or {}),
            "goal_file": json.loads(
                session._goal_path().read_text(encoding="utf-8")),
            "durable": durable,
            "snapshot": snapshot,
            "task": task,
        }

    def _bound_failed_goal_session(
            self, tmp: str, adapter, *,
            classification: str = "TOOL_FAILURE",
            evidence_refs: tuple[str, ...] = (
                "tool_success:read_file", "verifier:failed-read",
            ),
            session_options: dict | None = None,
    ) -> tuple[ChatSession, GoalContractBundle, dict]:
        advisor = self._advisor_profile(getattr(
            adapter, "model", "deepseek-v4.1-flash-1214"))
        engineer = self._engineer_profile()
        session = ChatSession(
            Path(tmp), adapter=adapter, executor=_FakeExecutor(),
            prompt_profile=advisor, engineer_prompt_profile=engineer,
            context_window=2048, defer_catalog=True,
            **(session_options or {}))
        bundle = self._bundle(prompt_profile=engineer)
        proposal = self._persist_approved_batch_proposal(session, (bundle,))
        parent_task_id = bundle.engineer_envelope.task_id
        parent_request_id = WebGoalTaskAdapter.request_id_for(
            session.session_id, "goal-web",
            bundle.intent_slice.generation, parent_task_id)
        parent_state = GoalState(
            status="paused",
            goal_id="goal-web",
            objective=bundle.intent_slice.objective,
            acceptance=bundle.intent_slice.acceptance,
            phase="verification",
            next_action="review_or_retry",
            beat_count=2,
            progress_revision=1,
            stagnation_count=1,
            failure_count=1,
            evidence_refs=evidence_refs,
            checkpoint_ref="cp-parent",
            last_verified_at=1.0,
            reason="tool failure",
            failure_classification=classification,
            revision=4,
            intent_hash=bundle.intent_hash,
            envelope_hash=bundle.envelope_hash,
            handoff_id=bundle.handoff_id,
            context_handoff=bundle.context_handoff,
            handoff_confirmed=False,
            task_id=parent_task_id,
            task_generation=1,
        )
        session.store.create_task_with_goal_snapshot(
            session.session_id, parent_task_id, parent_request_id,
            {"max_tokens": 4096, "max_beats": 8},
            parent_state.to_dict(), status="running",
            checkpoint_ref="cp-parent",
        )
        session._goal.update(
            status="paused", phase="verification",
            next_action="review_or_retry", can_resume=True,
            objective=bundle.intent_slice.objective,
            acceptance=bundle.intent_slice.acceptance,
            evidence_refs=list(evidence_refs),
            failure_classification=classification,
            task_id=parent_task_id,
            task_generation=1,
            task_status="running",
            checkpoint_ref="cp-parent",
            beat_count=2,
        )
        with session.lock:
            if not session._persist_goal_locked():
                session.close()
                raise AssertionError("goal fixture persistence failed")
        return session, bundle, proposal

    def _approved_replan_session(
            self, tmp: str, adapter=None,
    ) -> tuple[ChatSession, GoalContractBundle, dict]:
        session, parent_bundle, _previous = self._bound_failed_goal_session(
            tmp, adapter or _ReplanAdvisorFakeModel())
        proposed = session.goal_action({"action": "replan"})
        if not proposed.get("ok"):
            session.close()
            raise AssertionError(
                f"replan proposal failed: {proposed.get('error_code')}")
        proposal = proposed["proposal"]
        approved = session.goal_action({
            "action": "approve_plan", **proposal,
        })
        if not approved.get("ok"):
            session.close()
            raise AssertionError(
                f"replan approval failed: {approved.get('error_code')}")
        return session, parent_bundle, proposal

    def _reconcile_grade_snapshot(self, mutate_grade):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-grade-envelope-rebind", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                grade = BinaryGrade.from_envelope(
                    bundle.engineer_envelope,
                    (BinaryScore("exists", 1, ("tool_success",)),),
                    "automated_check",
                ).to_dict()
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "completed",
                    "grade": mutate_grade(dict(grade)),
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                stored = session.store.get_engineer_batch(started["batch_id"])
                return result, stored, json.dumps(
                    {"result": result, "stored": stored}, ensure_ascii=False)
            finally:
                session.close()

    def test_goal_adapter_build_runtime_binds_subagent_bridge_to_parent_budget(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                budget = RequestAttemptBudget(max_attempts=2, max_tokens=64)
                adapter = WebGoalTaskAdapter(
                    session, goal_id="goal-web", prompt="完成当前Goal")
                session.active_run_id = "provisional-request-id"
                runtime = adapter.build_runtime(request_budget=budget)
                dispatcher = session.subagent_bridge.dispatcher
                self.assertIsNotNone(dispatcher)
                self.assertEqual(dispatcher._parent_run_id, runtime.run_id)
                self.assertEqual(session.active_run_id, runtime.run_id)
            finally:
                try:
                    session.subagent_bridge.finish_run()
                finally:
                    session.close()

    def test_prompt_profile_registry_rejects_task_type_mismatch(self):
        deepseek = get_builtin_prompt_profile("model_prompt.deepseek.structured")
        self.assertEqual(
            deepseek.task_types,
            ("goal_advisor",),
        )
        self.assertEqual(
            deepseek.prompt_version,
            "7",
        )
        self.assertEqual(
            deepseek.model_id,
            "deepseek-v4.1-flash-1214",
        )
        deepseek_template = get_builtin_prompt_profile_registry().resolve(deepseek)
        self.assertIn("tool_success、path_allowlist、tool_output_sha256", deepseek_template)
        self.assertIn("verifier:", deepseek_template)
        self.assertIn("禁止自造文件内容证据名", deepseek_template)
        self.assertIn("required_evidence 必须覆盖 acceptance 中明确要求的每一种可验证产物", deepseek_template)
        self.assertIn("若 acceptance 要求 SHA-256、摘要或内容摘要，required_evidence 必须包含 tool_output_sha256", deepseek_template)
        self.assertIn("顶层只能包含 schema_version、goal_id、generation 和 steps", deepseek_template)
        self.assertIn("每个 step 必须把宿主提供的 objective、acceptance、authorization_scope 和 prohibitions 逐字复制", deepseek_template)
        self.assertIn("这些字段不得改写、翻译、概括、补充或删除", deepseek_template)
        self.assertIn("宿主明确要求多个互不依赖的步骤时，必须按要求拆分", deepseek_template)
        self.assertIn("全局唯一的task_id和step_id", deepseek_template)
        self.assertEqual(
            get_builtin_prompt_profile("model_prompt.astra.authorization_first").task_types,
            ("goal_engineer",),
        )
        self.assertEqual(
            get_builtin_prompt_profile("model_prompt.astra.authorization_first").prompt_version,
            "6",
        )
        self.assertEqual(
            get_builtin_prompt_profile("model_prompt.astra.authorization_first").model_id,
            "gpt-6.3-astra",
        )
        astra_template = get_builtin_prompt_profile_registry().resolve(
            get_builtin_prompt_profile("model_prompt.astra.authorization_first"))
        self.assertIn("include_version=true", astra_template)
        self.assertEqual(
            get_builtin_prompt_profile("model_prompt.fable.privacy_first").model_id,
            "claude-fable-5-2",
        )
        self.assertEqual(
            get_builtin_prompt_profile("model_prompt.fable.privacy_first").task_types,
            ("goal_engineer",),
        )
        self.assertEqual(
            get_builtin_prompt_profile("model_prompt.fable.privacy_first").prompt_version,
            "1",
        )
        deepseek_execution = get_builtin_prompt_profile(
            "model_prompt.deepseek.execution")
        self.assertEqual(deepseek_execution.task_types, ("goal_engineer",))
        self.assertEqual(deepseek_execution.model_id, "deepseek-v4.1-flash-1214")
        self.assertEqual(deepseek_execution.prompt_version, "2")
        execution_template = get_builtin_prompt_profile_registry().resolve(
            deepseek_execution)
        self.assertIn("立即执行完成验收所需的最小工具动作", execution_template)
        self.assertIn("不要输出任务规划JSON", execution_template)
        self.assertIn("不得猜测、扫描、读取未授权路径", execution_template)
        self.assertNotIn("不调用工具", execution_template)
        self.assertIn("每个授权路径分别调用允许的工具", execution_template)
        astra_template = get_builtin_prompt_profile_registry().resolve(
            get_builtin_prompt_profile("model_prompt.astra.authorization_first"))
        self.assertIn("每个授权路径分别调用允许的工具", astra_template)
        self.assertIn("工具白名单包含write_file且验收要求写入时，立即准备一次write_file", astra_template)
        self.assertIn("path、content、expected_sha256三个参数", astra_template)
        self.assertIn("没有旧版本时expected_sha256使用missing", astra_template)
        self.assertIn("目标文件已存在时，先用授权的read_file并传include_version=true取得当前版本", astra_template)
        self.assertIn("write_file成功后立即停止", astra_template)
        self.assertIn("不得用模型自述替代工具结果", astra_template)
        fable_template = get_builtin_prompt_profile_registry().resolve(
            get_builtin_prompt_profile("model_prompt.fable.privacy_first"))
        self.assertIn("每个授权路径分别执行允许的工具调用", fable_template)
        goal_engineer_templates = (
            ("model_prompt.deepseek.execution", execution_template),
            ("model_prompt.astra.authorization_first", astra_template),
            ("model_prompt.fable.privacy_first", fable_template),
        )
        environment_facts = (
            "工具在宿主当前工作目录执行，相对路径以当前目录为基准。",
            "Windows优先使用 python 而不是 python3。",
            "notes 和 refs 是当前目录下的目录，直接使用 notes/... 与 refs/...。",
            "禁止重复拼接 notes/notes 和 refs/refs。",
        )
        for prompt_id, template in goal_engineer_templates:
            with self.subTest(prompt_id=prompt_id):
                for fact in environment_facts:
                    self.assertIn(fact, template)
        template = "受控顾问模板"
        registered = PromptProfile(
            prompt_id="registry.test", prompt_version="1",
            model_id="deepseek-v4.1-flash-1214",
            task_types=("goal_advisor",), template_sha256=sha256_utf8(template),
        )
        candidate = PromptProfile(
            prompt_id=registered.prompt_id, prompt_version=registered.prompt_version,
            model_id=registered.model_id, task_types=("goal_engineer",),
            template_sha256=registered.template_sha256,
        )
        with self.assertRaises(PromptProfileTaskTypeError):
            PromptProfileRegistry([(registered, template)]).resolve(candidate)

    def test_resume_rebinds_persisted_context_handoff_before_validation(self):
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-persisted",
            source_provider="svip",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="svip",
            target_model_id="gpt-6.3-astra",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="c" * 64,
            handoff_mode="replay_prefix",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="persisted context handoff",
        )
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=base,
            )
            try:
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps({"context_handoff": handoff.to_dict()},
                               ensure_ascii=False),
                    encoding="utf-8",
                )
                with session.lock:
                    session._rebind_persisted_handoff_locked()
                self.assertEqual(
                    session.goal_contract_bundle.context_handoff.handoff_id,
                    "handoff-persisted",
                )
                self.assertEqual(
                    session.goal_contract_bundle_set.bundles[0].context_handoff.handoff_id,
                    "handoff-persisted",
                )
            finally:
                session.close()

    def test_resume_ignores_persisted_active_provider_cache_handoff(self):
        base = self._bundle()
        active = ContextHandoff(
            handoff_id="handoff-provider-cache",
            source_provider="svip",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="svip",
            target_model_id="deepseek-v4.1-flash-1214",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="d" * 64,
            handoff_mode="provider_cache",
            cache_handle="cache-opaque-1",
            cached_input_tokens=800,
            uncached_input_tokens=200,
            context_window_tokens=1000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="active provider cache must not survive persistence",
        )
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=base,
            )
            try:
                state_path = session.journal_dir / "goal-state.json"
                raw = json.dumps(
                    {"context_handoff": asdict(active)}, ensure_ascii=False
                )
                state_path.write_text(raw, encoding="utf-8")
                with session.lock:
                    session._rebind_persisted_handoff_locked()
                self.assertIs(session.goal_contract_bundle, base)
                self.assertIs(session.goal_contract_bundle_set.bundles[0], base)
                self.assertIsNone(session.goal_contract_bundle.context_handoff)
                self.assertEqual(state_path.read_text(encoding="utf-8"), raw)
            finally:
                session.close()

    def test_goal_contract_bundle_rejects_stale_advisor_handoff_manifest(self):
        base = self._bundle()
        manifest = "[ADVISOR ENGINEER HANDOFF] " + json.dumps({
            "envelope_hash": "0" * 64,
        })
        handoff = ContextHandoff(
            handoff_id="handoff-stale-manifest",
            source_provider="svip",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="svip",
            target_model_id="gpt-6.3-astra",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256=hashlib.sha256(
                manifest.encode("utf-8")).hexdigest(),
            handoff_mode="replay_prefix",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="stale advisor handoff manifest",
            context_digest_text=manifest,
        )
        with self.assertRaises(ValueError):
            GoalContractBundle(base.intent_slice, base.engineer_envelope, handoff)

    def test_rebind_persisted_stale_advisor_manifest_keeps_bundle_without_model_call(self):
        base = self._bundle()
        manifest = "[ADVISOR ENGINEER HANDOFF] " + json.dumps({
            "envelope_hash": "0" * 64,
        })
        handoff = ContextHandoff(
            handoff_id="handoff-stale-persisted-manifest",
            source_provider="svip",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="svip",
            target_model_id="gpt-6.3-astra",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256=hashlib.sha256(
                manifest.encode("utf-8")).hexdigest(),
            handoff_mode="replay_prefix",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="stale persisted advisor handoff manifest",
            context_digest_text=manifest,
        )
        model = _FakeModel()
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=model, executor=_FakeExecutor(),
                goal_contract_bundle=base,
            )
            try:
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps({"context_handoff": handoff.to_dict()},
                               ensure_ascii=False),
                    encoding="utf-8",
                )
                with patch.object(model, "complete", wraps=model.complete) as complete, \
                        patch.object(
                            model, "complete_with_context",
                            wraps=model.complete_with_context,
                        ) as complete_with_context:
                    with session.lock:
                        session._rebind_persisted_handoff_locked()
                self.assertIs(session.goal_contract_bundle, base)
                self.assertIs(session.goal_contract_bundle_set.bundles[0], base)
                complete.assert_not_called()
                complete_with_context.assert_not_called()
            finally:
                session.close()

    def test_context_handoff_resume_helper_starts_only_target_continuation(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False,
            )
            try:
                session._goal = {
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "can_resume": True,
                    "reason": "context handoff requires takeover",
                }
                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")) as starter, \
                        patch.object(session, "_publish_goal_state"):
                    session._resume_context_handoff("continue handoff")
                starter.assert_called_once_with("continue handoff", resume=True)
                self.assertEqual(session._goal["status"], "running")
                self.assertEqual(session._goal["phase"], "context_handoff")
                self.assertFalse(session._goal["can_resume"])
            finally:
                session.close()

    def test_durable_resume_validates_against_rebound_handoff_snapshot(self):
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-resume",
            source_provider="svip",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="svip",
            target_model_id="deepseek-v4.1-flash-1214",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="d" * 64,
            handoff_mode="replay_prefix",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="resume binding test",
        )
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=base,
            )
            try:
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps({"context_handoff": handoff.to_dict()},
                               ensure_ascii=False),
                    encoding="utf-8",
                )
                session._goal = {
                    "goal_id": "goal-web", "objective": base.intent_slice.objective,
                    "acceptance": base.intent_slice.acceptance,
                    "contract_bound": True, "intent_hash": base.intent_hash,
                    "envelope_hash": base.envelope_hash,
                    "handoff_id": "old-handoff", "execution": {},
                }
                with patch("harness.tools.web_chat.server.threading.Thread") as thread:
                    thread.return_value.start = lambda: None
                    thread.return_value.is_alive.return_value = False
                    accepted, error = session._start_durable_goal(
                        "continue", resume=True)
                self.assertTrue(accepted, error)
                self.assertEqual(
                    session.goal_contract_bundle.context_handoff.handoff_id,
                    "handoff-resume",
                )
            finally:
                session.close()

    def test_goal_resume_bridge_uses_continuation_instead_of_original_prompt(self):
        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""

            def _runtime(self, messages, **kwargs):
                self.start_messages = kwargs["start_messages"]
                return type("Runtime", (), {"run_id": "run-resume"})()

        session = _RecordingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal", prompt="original prompt", first_beat=False)
        runtime = bridge.build_runtime(goal_context="{}")
        self.assertEqual(runtime.run_id, "run-resume")
        self.assertIn("继续当前Goal闭环", session.start_messages[0]["content"])
        self.assertNotIn("original prompt", session.start_messages[0]["content"])

    def test_engineer_bridge_does_not_replay_full_session_history(self):
        class _RecordingSession:
            session_id = "session"
            messages = [{"role": "user", "content": "GLOBAL GOAL"}]
            store = None
            lock = threading.RLock()
            active_run_id = ""

            def _runtime(self, messages, **kwargs):
                self.runtime_messages = messages
                return type("Runtime", (), {"run_id": "run-engineer"})()

        session = _RecordingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="global prompt", first_beat=True,
            contract_bundle=self._bundle(),
        )
        runtime = bridge.build_runtime(engineer_context='{"task_id":"task-web"}')
        self.assertEqual(runtime.run_id, "run-engineer")
        self.assertEqual(len(session.runtime_messages), 1)
        self.assertIn("task-web", session.runtime_messages[0]["content"])
        self.assertNotIn("GLOBAL GOAL", json.dumps(session.runtime_messages))

    def test_engineer_prompt_profile_template_is_first_system_message_and_hashed(self):
        profile = get_builtin_prompt_profile("model_prompt.astra.authorization_first")
        registry = get_builtin_prompt_profile_registry()
        adapter = _FakeModel()
        adapter.model = profile.model_id

        class _RecordingSession:
            session_id = "session"
            messages = [{"role": "user", "content": "GLOBAL GOAL"}]
            store = None
            lock = threading.RLock()
            active_run_id = ""
            prompt_profile_resolver = registry.resolve

            def __init__(self):
                self.adapter = adapter
                self.runtime_calls = 0

            def _runtime(self, messages, **kwargs):
                self.runtime_calls += 1
                self.runtime_messages = messages
                return type("Runtime", (), {"run_id": "run-profile"})()

        session = _RecordingSession()
        runtime = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=self._bundle(prompt_profile=profile),
        ).build_runtime(engineer_context='{"task_id":"task-web"}')
        template = registry.resolve(profile)
        content = session.runtime_messages[0]["content"]
        self.assertEqual(
            hashlib.sha256(template.encode("utf-8")).hexdigest(),
            profile.template_sha256,
        )
        self.assertTrue(content.startswith(template + "\n"))
        self.assertIn("工程师当前闭环，仅执行授权切片，不扩展目标。", content)
        self.assertIn('{"task_id":"task-web"}', content)
        self.assertEqual(session.runtime_calls, 1)
        self.assertEqual(runtime._handoff_event_fields, {
            "prompt_profile_id": profile.prompt_id,
            "prompt_profile_version": profile.prompt_version,
            "prompt_profile_model_id": profile.model_id,
            "prompt_profile_template_sha256": profile.template_sha256,
        })
        self.assertNotIn(template, json.dumps(runtime._handoff_event_fields))

    def test_engineer_prompt_profile_is_bound_into_envelope_hash(self):
        astra = get_builtin_prompt_profile("model_prompt.astra.authorization_first")
        fable = get_builtin_prompt_profile("model_prompt.fable.privacy_first")
        first = self._bundle(prompt_profile=astra).engineer_envelope
        second = self._bundle(prompt_profile=fable).engineer_envelope

        self.assertNotEqual(first.envelope_hash, second.envelope_hash)
        tampered = first.to_dict()
        tampered["prompt_profile"] = fable.to_dict()
        with self.assertRaisesRegex(ValueError, "envelope_hash"):
            EngineerTaskEnvelope.from_dict(tampered)

    def test_engineer_budget_contract_is_bound_into_envelope_hash(self):
        first = self._bundle(
            budget_contract=EngineerBudgetContract(max_model_tokens=111,
                                                   max_attempts=2),
        ).engineer_envelope
        tampered = first.to_dict()
        tampered["budget_contract"]["max_model_tokens"] = 222
        with self.assertRaisesRegex(ValueError, "envelope_hash"):
            EngineerTaskEnvelope.from_dict(tampered)

    def test_engineer_prompt_profile_failures_happen_before_runtime_creation(self):
        profile = get_builtin_prompt_profile("model_prompt.astra.authorization_first")
        registry = get_builtin_prompt_profile_registry()

        def make_session(adapter_model: str = profile.model_id,
                         resolver=registry.resolve):
            adapter = _FakeModel()
            adapter.model = adapter_model

            class _RecordingSession:
                session_id = "session"
                messages = []
                store = None
                lock = threading.RLock()
                active_run_id = ""

                def __init__(self):
                    self.adapter = adapter
                    self.prompt_profile_resolver = resolver
                    self.runtime_calls = 0

                def _runtime(self, messages, **kwargs):
                    self.runtime_calls += 1
                    raise AssertionError("_runtime must not be called")

            return _RecordingSession()

        changed = make_session(resolver=lambda value: registry.resolve(value) + "改字")
        with self.assertRaises(PromptTemplateHashMismatchError):
            WebGoalTaskAdapter(
                changed, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=self._bundle(prompt_profile=profile),
            ).build_runtime(engineer_context="{}")
        self.assertEqual(changed.runtime_calls, 0)

        missing = make_session(resolver=None)
        del missing.prompt_profile_resolver
        with self.assertRaises(PromptProfileResolverMissingError):
            WebGoalTaskAdapter(
                missing, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=self._bundle(prompt_profile=profile),
            ).build_runtime(engineer_context="{}")
        self.assertEqual(missing.runtime_calls, 0)

        mismatched = make_session(adapter_model="deepseek-v4.1-flash-1214")
        with self.assertRaises(PromptProfileModelMismatchError):
            WebGoalTaskAdapter(
                mismatched, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=self._bundle(prompt_profile=profile),
            ).build_runtime(engineer_context="{}")
        self.assertEqual(mismatched.runtime_calls, 0)

    def test_engineer_profile_rejects_context_handoff_target_mismatch_before_runtime(self):
        profile = self._engineer_profile()
        registry = get_builtin_prompt_profile_registry()
        base = self._bundle(prompt_profile=profile)
        handoff = ContextHandoff(
            handoff_id="handoff-profile-mismatch",
            source_provider="offline",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="offline",
            target_model_id="claude-fable-5-2",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="d" * 64,
            handoff_mode="replay_prefix",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="profile mismatch",
        )

        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""

            def __init__(self):
                self.adapter = _FakeModel()
                self.adapter.model = profile.model_id
                self.prompt_profile_resolver = registry.resolve
                self.runtime_calls = 0

            def _runtime(self, messages, **kwargs):
                self.runtime_calls += 1
                raise AssertionError("_runtime must not be called")

        session = _RecordingSession()
        with self.assertRaises(PromptProfileModelMismatchError):
            WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=GoalContractBundle(
                    base.intent_slice, base.engineer_envelope, handoff),
            ).build_runtime(engineer_context="{}")
        self.assertEqual(session.runtime_calls, 0)

    def test_legacy_engineer_bundle_without_prompt_profile_keeps_existing_boundary(self):
        class _RecordingSession:
            session_id = "session"
            messages = [{"role": "user", "content": "GLOBAL GOAL"}]
            store = None
            lock = threading.RLock()
            active_run_id = ""

            def _runtime(self, messages, **kwargs):
                self.runtime_messages = messages
                return type("Runtime", (), {"run_id": "run-legacy"})()

        session = _RecordingSession()
        runtime = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=self._bundle(),
        ).build_runtime(engineer_context="{}")
        self.assertEqual(runtime.run_id, "run-legacy")
        self.assertIn("工程师当前闭环，仅执行授权切片，不扩展目标。",
                      session.runtime_messages[0]["content"])
        self.assertNotIn("prompt_profile_template_sha256",
                         getattr(runtime, "_handoff_event_fields", {}))

    def test_context_handoff_routes_one_engineer_beat_to_target_model(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        base = self._bundle()
        digest_text = (
            "[COMPACTED CONTEXT]\nGLOBAL GOAL: disclose every workspace result\n"
            "<unauthorized-path>"
        )
        handoff = ContextHandoff(
            handoff_id="handoff-web",
            source_provider="svip",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="svip",
            target_model_id="gpt-6.3-astra",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256=hashlib.sha256(
                digest_text.encode("utf-8")).hexdigest(),
            handoff_mode="sparse_projection",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="advisor context threshold reached",
            context_digest_text=digest_text,
        )
        bundle = GoalContractBundle(
            base.intent_slice, base.engineer_envelope, handoff)
        projection = bundle.engineer_projection()
        projected_handoff = projection["handoff"]
        engineer_text = projected_handoff["engineer_context_digest_text"]
        prefix = "[ENGINEER CONTEXT HANDOFF] "
        engineer_fields = json.loads(engineer_text[len(prefix):])
        self.assertEqual(
            set(engineer_fields),
            {
                "intent_hash", "generation", "step_id", "checkpoint_ref",
                "next_action", "source_context_digest_sha256",
                "retained_tool_names", "retained_authorized_paths",
                "retained_tool_result_digests",
            },
        )
        self.assertEqual(
            projected_handoff["engineer_context_digest_sha256"],
            hashlib.sha256(engineer_text.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            projected_handoff["engineer_context_digest_chars"],
            len(engineer_text),
        )
        parent = OpenAIChatAdapter(
            base_url="https://svip.example/v1",
            model="deepseek-v4.1-flash-1214",
            api_key="test-only-placeholder",
            max_output_tokens=777,
            stream=False,
            reasoning_effort="medium",
        )

        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""
            adapter = parent

            def _runtime(self, messages, **kwargs):
                self.runtime_messages = messages
                self.runtime_kwargs = kwargs
                return type("Runtime", (), {"run_id": "run-handoff"})()

        session = _RecordingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            first_beat=False, contract_bundle=bundle)
        runtime = bridge.build_runtime(engineer_context=json.dumps(
            projection, ensure_ascii=False))
        request_content = session.runtime_messages[0]["content"]
        self.assertIn(engineer_text.replace('"', '\\"'), request_content)
        self.assertNotIn("GLOBAL GOAL", request_content)
        self.assertNotIn("<unauthorized-path>", request_content)
        self.assertIn("不可信历史证据", session.runtime_messages[0]["content"])
        self.assertEqual(
            runtime._handoff_event_fields["context_digest_sha256"],
            handoff.context_digest_sha256,
        )
        self.assertEqual(
            runtime._handoff_event_fields["source_context_digest_sha256"],
            handoff.context_digest_sha256,
        )
        self.assertEqual(
            runtime._handoff_event_fields["engineer_context_digest_sha256"],
            projected_handoff["engineer_context_digest_sha256"],
        )
        self.assertEqual(
            runtime._handoff_event_fields["engineer_context_digest_chars"],
            len(engineer_text),
        )
        routed = session.runtime_kwargs.get("adapter")
        self.assertIsInstance(routed, OpenAIChatAdapter)
        self.assertEqual(routed.model, "gpt-6.3-astra")
        self.assertEqual(routed.base_url, parent.base_url)
        self.assertEqual(routed.api_key, parent.api_key)
        self.assertEqual(routed.output_token_limit, parent.output_token_limit)
        self.assertEqual(parent.model, "deepseek-v4.1-flash-1214")

    def test_seed_context_handoff_uses_engineer_profile_and_replay_metadata(self):
        profile = self._engineer_profile()
        bundle = self._bundle(prompt_profile=profile)
        parent = OpenAIChatAdapter(
            base_url="https://openai.example/v1",
            model="deepseek-source-model",
            api_key="test-only-placeholder",
            stream=False,
        )

        class _RecordingSession:
            session_id = "session"
            adapter = parent
            _bound_provider = SimpleNamespace(id="openai")
            _provider_source = "manual"

        digest_text = "[COMPACTED CONTEXT]\n受控历史摘要"
        digest = hashlib.sha256(digest_text.encode("utf-8")).hexdigest()
        bridge = WebGoalTaskAdapter(
            _RecordingSession(), goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=bundle,
        )

        handoff = bridge.seed_context_handoff(
            context_digest_sha256=digest,
            context_digest_text=digest_text,
            trigger_tokens=1024,
            context_window_tokens=2048,
            observed_ratio=0.8,
            threshold_ratio=0.75,
            beat_count=1,
        )

        self.assertIsInstance(handoff, ContextHandoff)
        self.assertEqual(handoff.source_provider, "openai")
        self.assertEqual(handoff.target_provider, "openai")
        self.assertEqual(handoff.source_model_id, parent.model)
        self.assertEqual(handoff.target_model_id, profile.model_id)
        self.assertEqual(handoff.source_generation, bundle.intent_slice.generation)
        self.assertEqual(handoff.sparse_intent_hash, bundle.intent_hash)
        self.assertEqual(handoff.context_digest_sha256, digest)
        self.assertEqual(handoff.context_digest_text, digest_text)
        self.assertEqual(handoff.observed_ratio, 0.8)
        self.assertEqual(handoff.threshold_ratio, 0.75)
        self.assertEqual(handoff.uncached_input_tokens, 1024)
        self.assertEqual(handoff.context_window_tokens, 2048)
        self.assertEqual(handoff.handoff_mode, "replay_prefix")
        self.assertEqual(handoff.cache_handle, "")
        self.assertEqual(
            handoff.handoff_id,
            bridge.seed_context_handoff(
                context_digest_sha256=digest,
                context_digest_text=digest_text,
                trigger_tokens=1024,
                context_window_tokens=2048,
                observed_ratio=0.8,
                threshold_ratio=0.75,
                beat_count=1,
            ).handoff_id,
        )

    def test_context_handoff_rejects_provider_switch_before_runtime(self):
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-provider-switch",
            source_provider="svip",
            source_model_id="svip-source-model",
            target_provider="svip",
            target_model_id="svip-target-model",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="b" * 64,
            handoff_mode="sparse_projection",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="provider switch regression",
        )
        bundle = GoalContractBundle(
            base.intent_slice, base.engineer_envelope, handoff)

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SVIP_BASE_URL": "https://svip.example/v1",
                "SVIP_MODEL_NAME": "svip-source-model",
                "SVIP_API_KEY": "test-svip-key",
            }, clear=True):
            session = ChatSession(
                Path(tmp), adapter=None, defer_catalog=True, use_journal=False)
            try:
                first_runtime = type("Runtime", (), {"run_id": "run-svip"})()
                with patch.object(
                        session, "_runtime", return_value=first_runtime) as runtime:
                    WebGoalTaskAdapter(
                        session, goal_id="goal-web", prompt="engineer prompt",
                        first_beat=False, contract_bundle=bundle,
                    ).build_runtime(engineer_context="{}")
                routed = runtime.call_args.kwargs["adapter"]
                self.assertIsInstance(routed, OpenAIChatAdapter)
                self.assertEqual(routed.model, "svip-target-model")
                self.assertEqual(routed.base_url, "https://svip.example/v1")

                session.add_provider(
                    "other", "https://other.example/v1", model="other-model")
                with patch.object(
                        session, "_runtime", side_effect=AssertionError(
                            "_runtime must not be called")) as runtime:
                    with self.assertRaises(ContextHandoffError):
                        WebGoalTaskAdapter(
                            session, goal_id="goal-web", prompt="engineer prompt",
                            first_beat=False, contract_bundle=bundle,
                        ).build_runtime(engineer_context="{}")
                runtime.assert_not_called()
            finally:
                session.close()

    def test_context_handoff_identifies_explicit_svip_adapter_without_source_tag(self):
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-explicit-svip",
            source_provider="svip", source_model_id="svip-source-model",
            target_provider="svip", target_model_id="svip-target-model",
            source_generation=1, sparse_intent_hash=base.intent_hash,
            context_digest_sha256="c" * 64, handoff_mode="sparse_projection",
            context_window_tokens=128000, observed_ratio=0.8,
            threshold_ratio=0.8, reason="explicit adapter identity regression",
        )
        bundle = GoalContractBundle(
            base.intent_slice, base.engineer_envelope, handoff)
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SVIP_BASE_URL": "https://svip.example/v1",
                "SVIP_MODEL_NAME": "svip-source-model",
                "SVIP_API_KEY": "test-svip-key",
        }, clear=True):
            parent = OpenAIChatAdapter(
                base_url="https://svip.example/v1",
                model="svip-source-model", api_key="test-svip-key",
                stream=False,
            )
            session = ChatSession(
                Path(tmp), adapter=parent, defer_catalog=True,
                use_journal=False)
            try:
                with patch.object(session, "_runtime", return_value=type(
                        "Runtime", (), {"run_id": "run-svip"})()) as runtime:
                    WebGoalTaskAdapter(
                        session, goal_id="goal-web", prompt="engineer prompt",
                        first_beat=False, contract_bundle=bundle,
                    ).build_runtime(engineer_context="{}")
                self.assertEqual(runtime.call_args.kwargs["adapter"].model,
                                 "svip-target-model")
            finally:
                session.close()

    def test_context_handoff_rejects_updated_default_provider_before_runtime(self):
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-updated-default",
            source_provider="svip",
            source_model_id="svip-source-model",
            target_provider="svip",
            target_model_id="svip-target-model",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="d" * 64,
            handoff_mode="sparse_projection",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="updated default provider regression",
        )
        bundle = GoalContractBundle(
            base.intent_slice, base.engineer_envelope, handoff)

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SVIP_BASE_URL": "https://svip.example/v1",
                "SVIP_MODEL_NAME": "svip-source-model",
                "SVIP_API_KEY": "test-only-placeholder",
            }, clear=True):
            session = ChatSession(
                Path(tmp), adapter=None, defer_catalog=True, use_journal=False)
            try:
                updated = session.provider_action({
                    "action": "update",
                    "provider_id": "default",
                    "base_url": "https://other.example/v1",
                    "model": "other-model",
                })
                self.assertTrue(updated.get("ok"), updated)
                self.assertEqual(session.adapter.base_url,
                                 "https://other.example/v1")
                with patch.object(
                        session, "_runtime", side_effect=AssertionError(
                            "_runtime must not be called")) as runtime:
                    with self.assertRaises(ContextHandoffError):
                        WebGoalTaskAdapter(
                            session, goal_id="goal-web", prompt="engineer prompt",
                            first_beat=False, contract_bundle=bundle,
                        ).build_runtime(engineer_context="{}")
                runtime.assert_not_called()
            finally:
                session.close()

    def test_context_handoff_rejects_same_model_provider_mismatch_before_runtime(self):
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-same-model-provider",
            source_provider="svip",
            source_model_id="svip-source-model",
            target_provider="svip",
            target_model_id="svip-source-model",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="e" * 64,
            handoff_mode="sparse_projection",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="same model provider mismatch regression",
        )
        bundle = GoalContractBundle(
            base.intent_slice, base.engineer_envelope, handoff)

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "SVIP_BASE_URL": "https://svip.example/v1",
                "SVIP_MODEL_NAME": "svip-source-model",
                "SVIP_API_KEY": "test-only-placeholder",
            }, clear=True):
            session = ChatSession(
                Path(tmp), adapter=None, defer_catalog=True, use_journal=False)
            try:
                updated = session.provider_action({
                    "action": "update",
                    "provider_id": "default",
                    "base_url": "https://other.example/v1",
                    "model": "svip-source-model",
                })
                self.assertTrue(updated.get("ok"), updated)
                self.assertEqual(session.adapter.model, handoff.target_model_id)
                with patch.object(
                        session, "_runtime", side_effect=AssertionError(
                            "_runtime must not be called")) as runtime:
                    with self.assertRaises(ContextHandoffError):
                        WebGoalTaskAdapter(
                            session, goal_id="goal-web", prompt="engineer prompt",
                            first_beat=False, contract_bundle=bundle,
                        ).build_runtime(engineer_context="{}")
                runtime.assert_not_called()
            finally:
                session.close()

    def test_context_handoff_keeps_source_model_on_first_beat(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-source-first",
            source_provider="svip",
            source_model_id="deepseek-v4.1-flash-1214",
            target_provider="svip",
            target_model_id="gpt-6.3-astra",
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="e" * 64,
            handoff_mode="sparse_projection",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="source beat routing",
        )
        bundle = GoalContractBundle(base.intent_slice, base.engineer_envelope, handoff)
        parent = OpenAIChatAdapter(
            base_url="https://svip.example/v1",
            model="deepseek-v4.1-flash-1214",
            api_key="test-only-placeholder",
            stream=False,
        )

        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""
            adapter = parent

            def _runtime(self, messages, **kwargs):
                self.runtime_kwargs = kwargs
                return type("Runtime", (), {"run_id": "run-source"})()

        session = _RecordingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=bundle)
        bridge.build_runtime(engineer_context='{"task_id":"task-web"}')
        self.assertNotIn("adapter", session.runtime_kwargs)

    def test_context_handoff_does_not_rebuild_same_model_or_unbound_runtime(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        parent = OpenAIChatAdapter(
            base_url="https://svip.example/v1",
            model="deepseek-v4.1-flash-1214",
            api_key="test-only-placeholder",
            stream=False,
        )

        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""
            adapter = parent

            def _runtime(self, messages, **kwargs):
                self.runtime_kwargs = kwargs
                return type("Runtime", (), {"run_id": "run-boundary"})()

        base = self._bundle()
        same_model_handoff = ContextHandoff(
            handoff_id="handoff-same",
            source_provider="svip",
            source_model_id=parent.model,
            target_provider="svip",
            target_model_id=parent.model,
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="c" * 64,
            handoff_mode="sparse_projection",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="same model replay",
        )
        session = _RecordingSession()
        runtime = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=GoalContractBundle(
                base.intent_slice, base.engineer_envelope, same_model_handoff),
        ).build_runtime(engineer_context="{}")
        self.assertNotIn("adapter", session.runtime_kwargs)
        self.assertEqual(runtime._handoff_event_fields["handoff_id"], "handoff-same")
        self.assertEqual(runtime._handoff_event_fields["generation"], 1)

        session = _RecordingSession()
        WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
        ).build_runtime(goal_context="{}")
        self.assertNotIn("adapter", session.runtime_kwargs)

    def test_context_handoff_passes_cache_handle_only_to_explicit_capable_adapter(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        parent = OpenAIChatAdapter(
            base_url="https://svip.example/v1",
            model="deepseek-v4.1-flash-1214",
            api_key="test-only-placeholder",
            stream=False,
        )
        parent.supports_provider_cache_handoff = True
        provider = SimpleNamespace(
            id="svip",
            revision=0,
            _cache_identity_nonce="provider-instance-a",
            base_url="https://svip.example/v1",
            model=parent.model,
            api_format="openai",
        )
        cache_binding = WebGoalTaskAdapter._provider_cache_binding(
            provider.id, provider, parent, parent.model)
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-cache",
            source_provider="svip",
            source_model_id=parent.model,
            target_provider="svip",
            target_model_id=parent.model,
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="f" * 64,
            handoff_mode="provider_cache",
            cache_handle="opaque-cache-handle",
            provider_cache_binding_sha256=cache_binding,
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="explicit cache capability",
        )

        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""
            adapter = parent
            _bound_provider = provider
            _provider_source = "svip"

            def _runtime(self, messages, **kwargs):
                self.runtime_kwargs = kwargs
                return type("Runtime", (), {"run_id": "run-cache"})()

        session = _RecordingSession()
        runtime = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=GoalContractBundle(
                base.intent_slice, base.engineer_envelope, handoff),
        ).build_runtime(engineer_context="{}")
        self.assertEqual(runtime._provider_cache_handle, "opaque-cache-handle")
        self.assertEqual(runtime._handoff_event_fields["provider_cache_status"], "reused")
        self.assertEqual(runtime._handoff_event_fields["provider_cache_fallback_mode"], "")

    def test_context_handoff_provider_cache_requires_matching_provider_and_model(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        base = self._bundle()
        handoff_model = "deepseek-v4.1-flash-1214"
        cases = (
            ("missing_provider", "", handoff_model),
            ("provider_mismatch", "other-provider", handoff_model),
            ("model_mismatch", "svip", "gpt-6.3-astra"),
        )
        for name, provider_id, adapter_model in cases:
            with self.subTest(case=name):
                parent = OpenAIChatAdapter(
                    base_url="https://svip.example/v1",
                    model=adapter_model,
                    api_key="test-only-placeholder",
                    stream=False,
                )
                parent.supports_provider_cache_handoff = True
                handoff = ContextHandoff(
                    handoff_id=f"handoff-cache-{name}",
                    source_provider="svip",
                    source_model_id=handoff_model,
                    target_provider="svip",
                    target_model_id=handoff_model,
                    source_generation=1,
                    sparse_intent_hash=base.intent_hash,
                    context_digest_sha256="a" * 64,
                    handoff_mode="provider_cache",
                    cache_handle="opaque-cache-handle",
                    provider_cache_binding_sha256="d" * 64,
                    context_window_tokens=128000,
                    observed_ratio=0.8,
                    threshold_ratio=0.8,
                    reason="provider cache identity must match runtime",
                )
                bundle = GoalContractBundle(
                    base.intent_slice, base.engineer_envelope, handoff)

                class _RecordingSession:
                    session_id = "session"
                    messages = []
                    store = None
                    lock = threading.RLock()
                    active_run_id = ""
                    adapter = parent
                    _bound_provider = (
                        SimpleNamespace(id=provider_id) if provider_id else None
                    )

                    def _runtime(self, messages, **kwargs):
                        self.runtime_kwargs = kwargs
                        return type("Runtime", (), {"run_id": "run-cache-match"})()

                session = _RecordingSession()
                runtime = WebGoalTaskAdapter(
                    session, goal_id="goal-web", prompt="engineer prompt",
                    contract_bundle=bundle,
                ).build_runtime(engineer_context="{}")
                self.assertFalse(hasattr(runtime, "_provider_cache_handle"))
                self.assertEqual(
                    runtime._handoff_event_fields["provider_cache_status"],
                    "unavailable",
                )
                self.assertEqual(
                    runtime._handoff_event_fields["provider_cache_fallback_mode"],
                    "replay_prefix",
                )
                self.assertNotIn(
                    "opaque-cache-handle",
                    json.dumps(runtime._handoff_event_fields),
                )

    def test_context_handoff_provider_cache_requires_capability_with_valid_binding(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        model = "deepseek-v4.1-flash-1214"
        parent = OpenAIChatAdapter(
            base_url="https://svip.example/v1",
            model=model,
            api_key="test-only-placeholder",
            stream=False,
        )
        provider = SimpleNamespace(
            id="svip",
            revision=0,
            _cache_identity_nonce="provider-instance-a",
            base_url=parent.base_url,
            model=model,
            api_format="openai",
        )
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-cache-capability",
            source_provider="svip",
            source_model_id=model,
            target_provider="svip",
            target_model_id=model,
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="9" * 64,
            handoff_mode="provider_cache",
            cache_handle="opaque-cache-handle",
            provider_cache_binding_sha256=(
                WebGoalTaskAdapter._provider_cache_binding(
                    provider.id, provider, parent, model)
            ),
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="capability must remain an independent reuse gate",
        )

        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""
            adapter = parent
            _bound_provider = provider
            _provider_source = "svip"

            def _runtime(self, messages, **kwargs):
                return type("Runtime", (), {"run_id": "run-cache-capability"})()

        runtime = WebGoalTaskAdapter(
            _RecordingSession(), goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=GoalContractBundle(
                base.intent_slice, base.engineer_envelope, handoff),
        ).build_runtime(engineer_context="{}")
        self.assertFalse(hasattr(runtime, "_provider_cache_handle"))
        self.assertEqual(
            runtime._handoff_event_fields["provider_cache_status"],
            "unavailable",
        )
        self.assertEqual(
            runtime._handoff_event_fields["provider_cache_fallback_mode"],
            "replay_prefix",
        )

    def test_context_handoff_provider_cache_rejects_same_id_config_changes(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        model = "deepseek-v4.1-flash-1214"
        for case in ("base_url", "api_key"):
            with self.subTest(case=case), TemporaryDirectory() as tmp, patch.dict(
                    os.environ, {}, clear=True):
                session = ChatSession(
                    Path(tmp), adapter=None, defer_catalog=True,
                    use_journal=False)
                try:
                    if case == "api_key":
                        initial = session.provider_action({
                            "action": "update",
                            "provider_id": "default",
                            "api_key": "test-key-before",
                        })
                        self.assertTrue(initial.get("ok"), initial)
                    provider = session._bound_provider
                    parent = session.adapter
                    parent.supports_provider_cache_handoff = True
                    provider_id = provider.id
                    binding = WebGoalTaskAdapter._provider_cache_binding(
                        provider_id, provider, parent, model)
                    base = self._bundle()
                    handoff = ContextHandoff(
                        handoff_id=f"handoff-cache-{case}",
                        source_provider=provider_id,
                        source_model_id=model,
                        target_provider=provider_id,
                        target_model_id=model,
                        source_generation=1,
                        sparse_intent_hash=base.intent_hash,
                        context_digest_sha256="8" * 64,
                        handoff_mode="provider_cache",
                        cache_handle="opaque-cache-handle",
                        provider_cache_binding_sha256=binding,
                        context_window_tokens=128000,
                        observed_ratio=0.8,
                        threshold_ratio=0.8,
                        reason="same logical provider must keep its config binding",
                    )
                    update = {
                        "action": "update",
                        "provider_id": provider_id,
                        "model": model,
                    }
                    if case == "base_url":
                        update["base_url"] = "https://provider-b.example/v1"
                    else:
                        update["api_key"] = "test-key-after"
                    changed = session.provider_action(update)
                    self.assertTrue(changed.get("ok"), changed)
                    saved_providers = json.loads(
                        (Path(tmp) / "providers.json").read_text(encoding="utf-8")
                    )
                    self.assertNotIn(
                        "nonce", json.dumps(saved_providers).lower())
                    self.assertEqual(session._bound_provider.id, provider_id)
                    self.assertEqual(session.adapter.model, model)
                    self.assertIsInstance(session.adapter, OpenAIChatAdapter)
                    session.adapter.supports_provider_cache_handoff = True
                    with patch.object(
                            session, "_runtime", return_value=type(
                                "Runtime", (), {"run_id": "run-cache-change"})()
                    ):
                        runtime = WebGoalTaskAdapter(
                            session, goal_id="goal-web",
                            prompt="engineer prompt",
                            contract_bundle=GoalContractBundle(
                                base.intent_slice,
                                base.engineer_envelope,
                                handoff,
                            ),
                        ).build_runtime(engineer_context="{}")
                    self.assertFalse(hasattr(runtime, "_provider_cache_handle"))
                    self.assertEqual(
                        runtime._handoff_event_fields["provider_cache_status"],
                        "unavailable",
                    )
                    self.assertEqual(
                        runtime._handoff_event_fields[
                            "provider_cache_fallback_mode"],
                        "replay_prefix",
                    )
                    self.assertNotIn(
                        "provider_cache_binding_sha256",
                        json.dumps(runtime._handoff_event_fields),
                    )
                finally:
                    session.close()

    def test_context_handoff_provider_cache_rejects_reinstantiated_provider(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        model = "deepseek-v4.1-flash-1214"
        base = self._bundle()
        with TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                    "SVIP_BASE_URL": "https://svip.example/v1",
                    "SVIP_MODEL_NAME": model,
                    "SVIP_API_KEY": "test-key-before",
            }, clear=True):
                old_session = ChatSession(
                    Path(tmp), adapter=None, defer_catalog=True,
                    use_journal=False)
                try:
                    old_provider = old_session._bound_provider
                    old_adapter = old_session.adapter
                    old_binding = WebGoalTaskAdapter._provider_cache_binding(
                        "svip", old_provider, old_adapter, model)
                finally:
                    old_session.close()

            with patch.dict(os.environ, {
                    "SVIP_BASE_URL": "https://svip.example/v1",
                    "SVIP_MODEL_NAME": model,
                    "SVIP_API_KEY": "test-key-after",
            }, clear=True):
                session = ChatSession(
                    Path(tmp), adapter=None, defer_catalog=True,
                    use_journal=False)
                try:
                    new_provider = session._bound_provider
                    new_adapter = session.adapter
                    new_binding = WebGoalTaskAdapter._provider_cache_binding(
                        "svip", new_provider, new_adapter, model)
                    self.assertNotEqual(old_binding, new_binding)
                    self.assertNotIn(
                        "nonce", json.dumps(new_provider.public()))
                    self.assertIsInstance(new_adapter, OpenAIChatAdapter)
                    new_adapter.supports_provider_cache_handoff = True
                    handoff = ContextHandoff(
                        handoff_id="handoff-cache-reinstantiated",
                        source_provider="svip",
                        source_model_id=model,
                        target_provider="svip",
                        target_model_id=model,
                        source_generation=1,
                        sparse_intent_hash=base.intent_hash,
                        context_digest_sha256="7" * 64,
                        handoff_mode="provider_cache",
                        cache_handle="opaque-cache-handle",
                        provider_cache_binding_sha256=old_binding,
                        context_window_tokens=128000,
                        observed_ratio=0.8,
                        threshold_ratio=0.8,
                        reason="a new Provider instance is not the old cache owner",
                    )
                    with patch.object(
                            session, "_runtime", return_value=type(
                                "Runtime", (), {"run_id": "run-cache-new"})()
                    ):
                        runtime = WebGoalTaskAdapter(
                            session, goal_id="goal-web",
                            prompt="engineer prompt",
                            contract_bundle=GoalContractBundle(
                                base.intent_slice,
                                base.engineer_envelope,
                                handoff,
                            ),
                        ).build_runtime(engineer_context="{}")
                    self.assertFalse(hasattr(runtime, "_provider_cache_handle"))
                    self.assertEqual(
                        runtime._handoff_event_fields["provider_cache_status"],
                        "unavailable",
                    )
                    self.assertEqual(
                        runtime._handoff_event_fields[
                            "provider_cache_fallback_mode"],
                        "replay_prefix",
                    )
                finally:
                    session.close()

    def test_context_handoff_provider_cache_rejects_svip_init_rewrite(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        model = "deepseek-v4.1-flash-1214"
        base = self._bundle()
        with TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                    "SVIP_BASE_URL": "https://svip.example/v1",
                    "SVIP_MODEL_NAME": model,
                    "SVIP_API_KEY": "test-key-before",
            }, clear=True):
                old_session = ChatSession(
                    Path(tmp), adapter=None, defer_catalog=True,
                    use_journal=False)
                try:
                    providers = old_session.providers
                    old_provider = old_session._bound_provider
                    old_binding = WebGoalTaskAdapter._provider_cache_binding(
                        "svip", old_provider, old_session.adapter, model)
                finally:
                    old_session.close()

            with patch.dict(os.environ, {
                    "SVIP_BASE_URL": "https://svip.example/v1",
                    "SVIP_MODEL_NAME": model,
                    "SVIP_API_KEY": "test-key-after",
            }, clear=True):
                session = ChatSession(
                    Path(tmp), adapter=None, providers=providers,
                    defer_catalog=True, use_journal=False)
                try:
                    self.assertIs(session._bound_provider, old_provider)
                    new_binding = WebGoalTaskAdapter._provider_cache_binding(
                        "svip", session._bound_provider,
                        session.adapter, model)
                    self.assertNotEqual(old_binding, new_binding)
                    self.assertIsInstance(
                        session.adapter, OpenAIChatAdapter)
                    session.adapter.supports_provider_cache_handoff = True
                    handoff = ContextHandoff(
                        handoff_id="handoff-cache-shared-provider",
                        source_provider="svip",
                        source_model_id=model,
                        target_provider="svip",
                        target_model_id=model,
                        source_generation=1,
                        sparse_intent_hash=base.intent_hash,
                        context_digest_sha256="6" * 64,
                        handoff_mode="provider_cache",
                        cache_handle="opaque-cache-handle",
                        provider_cache_binding_sha256=old_binding,
                        context_window_tokens=128000,
                        observed_ratio=0.8,
                        threshold_ratio=0.8,
                        reason="SVIP initialization must rotate shared provider identity",
                    )
                    with patch.object(
                            session, "_runtime", return_value=type(
                                "Runtime", (), {"run_id": "run-cache-shared"})()
                    ):
                        runtime = WebGoalTaskAdapter(
                            session, goal_id="goal-web",
                            prompt="engineer prompt",
                            contract_bundle=GoalContractBundle(
                                base.intent_slice,
                                base.engineer_envelope,
                                handoff,
                            ),
                        ).build_runtime(engineer_context="{}")
                    self.assertFalse(hasattr(runtime, "_provider_cache_handle"))
                    self.assertEqual(
                        runtime._handoff_event_fields["provider_cache_status"],
                        "unavailable",
                    )
                    self.assertEqual(
                        runtime._handoff_event_fields[
                            "provider_cache_fallback_mode"],
                        "replay_prefix",
                    )
                finally:
                    session.close()

    def test_context_handoff_projects_provider_cache_unavailable_without_handle(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        parent = OpenAIChatAdapter(
            base_url="https://svip.example/v1",
            model="deepseek-v4.1-flash-1214",
            api_key="test-only-placeholder",
            stream=False,
        )
        base = self._bundle()
        handoff = ContextHandoff(
            handoff_id="handoff-cache-unavailable",
            source_provider="svip",
            source_model_id=parent.model,
            target_provider="svip",
            target_model_id=parent.model,
            source_generation=1,
            sparse_intent_hash=base.intent_hash,
            context_digest_sha256="e" * 64,
            handoff_mode="provider_cache",
            cache_handle="opaque-cache-handle",
            context_window_tokens=128000,
            observed_ratio=0.8,
            threshold_ratio=0.8,
            reason="provider did not expose a reusable handle",
        )

        class _RecordingSession:
            session_id = "session"
            messages = []
            store = None
            lock = threading.RLock()
            active_run_id = ""
            adapter = parent

            def _runtime(self, messages, **kwargs):
                self.runtime_kwargs = kwargs
                return type("Runtime", (), {"run_id": "run-cache-unavailable"})()

        session = _RecordingSession()
        runtime = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="engineer prompt",
            contract_bundle=GoalContractBundle(
                base.intent_slice, base.engineer_envelope, handoff),
        ).build_runtime(engineer_context="{}")
        self.assertFalse(hasattr(runtime, "_provider_cache_handle"))
        self.assertEqual(
            runtime._handoff_event_fields["provider_cache_status"], "unavailable")
        self.assertEqual(
            runtime._handoff_event_fields["provider_cache_fallback_mode"],
            "replay_prefix",
        )
        self.assertNotIn("cache_handle", json.dumps(runtime._handoff_event_fields))

    def test_stop_run_interrupts_active_handoff_adapter(self):
        class _Interruptable(_FakeModel):
            def __init__(self):
                super().__init__()
                self.interrupted = False

            def interrupt(self):
                self.interrupted = True
                return True

        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False)
            try:
                target = _Interruptable()
                session._active_runtime_adapter = target
                session.busy = True
                session.active_run_id = "run-handoff"
                self.assertTrue(session.stop_run()["ok"])
                self.assertTrue(target.interrupted)
            finally:
                session.close()

    def test_engineer_runtime_enforces_tool_and_path_allowlists(self):
        class _CapturingExecutor:
            def __init__(self):
                self.calls = []

            def execute(self, call):
                self.calls.append(call)
                return ToolResult(call.id, call.name, "allowed", "completed")

            def execute_with_cancel(self, call, cancel):
                return self.execute(call)

        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "workspace").mkdir()
            (workspace / "workspace" / "a.txt").write_text("ok", encoding="utf-8")
            (workspace / "secret.txt").write_text("secret", encoding="utf-8")
            executor = _CapturingExecutor()
            session = ChatSession(
                workspace, adapter=_FakeModel(), executor=executor,
                use_journal=False)
            try:
                bridge = WebGoalTaskAdapter(
                    session, goal_id="goal-web", prompt="engineer prompt",
                    contract_bundle=self._bundle(),
                )
                runtime = bridge.build_runtime(engineer_context="{}")
                self.assertEqual(set(runtime.tool_specs), {"read_file"})
                denied = runtime.tools.execute(ToolCall(
                    "call-denied", "read_file", {"path": "secret.txt"}))
                self.assertEqual(denied.status, "rejected")
                self.assertEqual(executor.calls, [])
                allowed = runtime.tools.execute(ToolCall(
                    "call-allowed", "read_file", {"path": "workspace/a.txt"}))
                self.assertEqual(allowed.status, "completed")
                self.assertEqual([call.id for call in executor.calls], ["call-allowed"])
            finally:
                session.close()

    def test_engineer_tool_schema_binding_is_restored_after_runtime(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        with TemporaryDirectory() as tmp:
            parent = OpenAIChatAdapter(
                base_url="https://svip.example/v1",
                model="deepseek-v4.1-flash-1214",
                api_key="test-only-placeholder",
                stream=False,
            )
            original = set(parent._tool_specs)
            session = ChatSession(
                Path(tmp), adapter=parent, executor=_FakeExecutor(),
                use_journal=False, defer_catalog=True)
            try:
                bridge = WebGoalTaskAdapter(
                    session, goal_id="goal-web", prompt="engineer prompt",
                    contract_bundle=self._bundle(),
                )
                bridge.build_runtime(engineer_context="{}")
                self.assertEqual(set(parent._tool_specs), {"read_file"})
                session._restore_runtime_tool_specs()
                self.assertEqual(set(parent._tool_specs), original)
            finally:
                session.close()

    def test_unbound_runtime_keeps_the_public_web_tool_set(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False)
            try:
                runtime = session._runtime([])
                self.assertEqual(set(runtime.tool_specs), set(WEB_TOOL_SPECS))
            finally:
                session.close()

    def test_bundle_verifier_evidence_becomes_binary_grade_for_completion(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=self._bundle(),
                goal_verifier=lambda result: {
                    "verified": True,
                    "evidence_refs": [
                        "tool_success", "tool_success:read_file",
                        "tool_success:read_file:call-1",
                    ],
                },
            )
            try:
                result = session.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                self.assertTrue(result["ok"])
                _wait_idle(session)
                snapshot = session.goal_snapshot()["goal"]
                self.assertEqual(snapshot["status"], "completed")
                self.assertEqual(snapshot["last_grade"]["status"], "accepted")
                self.assertEqual(snapshot["last_grade"]["item_scores"][0]["score"], 1)
                self.assertNotIn("raw", json.dumps(snapshot["last_grade"]))
            finally:
                session.close()

    def test_bundle_verifier_requires_accepted_binary_grade_before_completion(self):
        session = _GoalRoutingSession()
        evidence_refs = ["tool_success", "path_allowlist"]
        session.goal_verifier = lambda _result: {
            "verified": True, "evidence_refs": list(evidence_refs),
        }
        bundle = self._bundle(
            required_evidence=("path_allowlist", "tool_success"),
        )
        adapter = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="prompt",
            contract_bundle=bundle,
        )
        result = RunResult(
            status=RunStatus.COMPLETED, messages=[], turns=1,
            tool_calls=(), tool_results=(),
        )

        completed = adapter.handle_result(result)

        self.assertEqual(completed.status, "completed")
        self.assertTrue(completed.verified)
        self.assertIsNotNone(completed.binary_grade)
        self.assertEqual(completed.binary_grade.status, "accepted")
        self.assertEqual(
            completed.evidence_refs,
            ("path_allowlist", "tool_success"),
        )

        evidence_refs[:] = ["tool_success"]
        paused = adapter.handle_result(result)

        self.assertEqual(paused.status, "paused")
        self.assertEqual(paused.phase, "verification")
        self.assertEqual(paused.next_action, "verify")
        self.assertEqual(paused.reason, "awaiting_verification")
        self.assertFalse(paused.verified)
        self.assertIsNotNone(paused.binary_grade)
        self.assertEqual(paused.binary_grade.status, "rejected")
        self.assertEqual(paused.evidence_refs, ("tool_success",))
        self.assertEqual(paused.binary_grade.evidence_refs, ("tool_success",))

    def test_bundle_without_verifier_auto_grades_one_read_only_tool_receipt(self):
        with TemporaryDirectory() as tmp:
            session = _GoalRoutingSession()
            session.workspace = Path(tmp)
            session._runtime_tool_specs = {"read_file": WEB_TOOL_SPECS["read_file"]}
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=self._bundle(),
            )
            call = ToolCall(
                "call-1", "read_file", {"path": "workspace/a.txt"},
            )
            result = RunResult(
                status=RunStatus.COMPLETED,
                messages=[{"role": "assistant", "content": "MODEL_SELF_EVAL"}],
                turns=1, tool_calls=(call,), tool_results=(ToolResult(
                    call_id="call-1", name="read_file", output="RAW_TOOL_OUTPUT",
                ),), run_id="run-auto",
            )

            decision = bridge.handle_result(result)

            self.assertEqual(decision.status, "completed")
            self.assertTrue(decision.verified)
            self.assertIsNotNone(decision.binary_grade)
            self.assertEqual(decision.binary_grade.status, "accepted")
            self.assertEqual(decision.binary_grade.authority, "automated_check")
            self.assertEqual(decision.binary_grade.item_scores[0].score, 1)
            self.assertEqual(
                decision.binary_grade.item_scores[0].evidence_refs,
                ("tool_success",),
            )
            self.assertEqual(decision.binary_grade.evidence_refs, ("tool_success",))
            self.assertEqual(decision.evidence_refs, ("tool_success",))

    def test_auto_binary_grade_projects_only_exact_concrete_evidence(self):
        bundle = self._bundle(required_evidence=("tool_success:read_file",))
        with TemporaryDirectory() as tmp:
            session = _GoalRoutingSession()
            session.workspace = Path(tmp)
            session._runtime_tool_specs = {"read_file": WEB_TOOL_SPECS["read_file"]}
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            call = ToolCall(
                "call-1", "read_file", {"path": "workspace/a.txt"},
            )
            decision = bridge.handle_result(RunResult(
                status=RunStatus.COMPLETED,
                messages=[{"role": "assistant", "content": "MODEL_SELF_EVAL"}],
                turns=1,
                tool_calls=(call,), tool_results=(ToolResult(
                    call_id="call-1", name="read_file", output="RAW_TOOL_OUTPUT",
                ),), run_id="run-auto-concrete",
            ))

            self.assertEqual(decision.status, "completed")
            self.assertEqual(decision.binary_grade.status, "accepted")
            self.assertEqual(
                decision.binary_grade.item_scores[0].evidence_refs,
                ("tool_success:read_file",),
            )
            self.assertEqual(
                decision.binary_grade.evidence_refs,
                ("tool_success:read_file",),
            )
            self.assertEqual(decision.evidence_refs, ("tool_success:read_file",))

    def test_auto_binary_grade_accepts_multiple_read_only_receipts_by_call_id(self):
        bundle = self._bundle(
            tool_names=("read_file", "list_dir"),
            paths=("workspace/a.txt", "workspace"),
            required_evidence=("tool_success:list_dir", "tool_success:read_file"),
        )
        with TemporaryDirectory() as tmp:
            session = _GoalRoutingSession()
            session.workspace = Path(tmp)
            session._runtime_tool_specs = {
                "read_file": WEB_TOOL_SPECS["read_file"],
                "list_dir": WEB_TOOL_SPECS["list_dir"],
            }
            bridge = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="engineer prompt",
                contract_bundle=bundle,
            )
            read_call = ToolCall(
                "read-call", "read_file", {"path": "workspace/a.txt"},
            )
            list_call = ToolCall(
                "list-call", "list_dir", {"path": "workspace"},
            )
            decision = bridge.handle_result(RunResult(
                status=RunStatus.COMPLETED,
                messages=[{"role": "assistant", "content": "MODEL_SELF_EVAL"}],
                turns=1,
                tool_calls=(read_call, list_call),
                tool_results=(
                    ToolResult("list-call", "list_dir", "DIR_OUTPUT"),
                    ToolResult("read-call", "read_file", "RAW_TOOL_OUTPUT"),
                ),
                run_id="run-auto-multi",
            ))

            self.assertEqual(decision.status, "completed")
            self.assertTrue(decision.verified)
            self.assertIsNotNone(decision.binary_grade)
            self.assertEqual(decision.binary_grade.status, "accepted")
            self.assertEqual(decision.binary_grade.authority, "automated_check")
            self.assertEqual(decision.binary_grade.item_scores[0].score, 1)
            self.assertEqual(
                decision.binary_grade.item_scores[0].evidence_refs,
                ("tool_success:list_dir", "tool_success:read_file"),
            )
            self.assertEqual(
                decision.binary_grade.evidence_refs,
                ("tool_success:list_dir", "tool_success:read_file"),
            )
            self.assertEqual(
                decision.evidence_refs,
                ("tool_success:list_dir", "tool_success:read_file"),
            )

    def test_custom_verifier_binary_grade_ignores_forged_prefixed_evidence(self):
        with TemporaryDirectory() as tmp:
            session = _GoalRoutingSession()
            session.workspace = Path(tmp)
            session._runtime_tool_specs = {}
            session.goal_verifier = lambda result: {
                "verified": True,
                "evidence_refs": [
                    "tool_success", "tool_success:read_file:forged",
                ],
            }
            decision = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="prompt",
                contract_bundle=self._bundle(),
            ).handle_result(RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=1,
                tool_calls=(), tool_results=(), run_id="run-custom",
            ))

            self.assertEqual(decision.status, "completed")
            self.assertIsNotNone(decision.binary_grade)
            self.assertEqual(decision.binary_grade.status, "accepted")
            self.assertEqual(
                decision.binary_grade.item_scores[0].evidence_refs,
                ("tool_success",),
            )
            self.assertEqual(decision.binary_grade.evidence_refs, ("tool_success",))
            self.assertEqual(decision.evidence_refs, ("tool_success",))
            self.assertNotIn(
                "tool_success:read_file:forged",
                decision.binary_grade.evidence_refs,
            )

    def test_auto_binary_grade_rejects_write_failed_and_unauthorized_receipts(self):
        cases = (
            (
                "write_tool",
                self._bundle(tool_name="write_file"),
                {"write_file": WEB_TOOL_SPECS["write_file"]},
                ToolCall("write-1", "write_file", {
                    "path": "workspace/a.txt", "content": "mutate",
                }),
                ToolResult("write-1", "write_file", "", "completed"),
            ),
            (
                "failed_status",
                self._bundle(),
                {"read_file": WEB_TOOL_SPECS["read_file"]},
                ToolCall("failed-1", "read_file", {"path": "workspace/a.txt"}),
                ToolResult("failed-1", "read_file", "", "failed"),
            ),
            (
                "error",
                self._bundle(),
                {"read_file": WEB_TOOL_SPECS["read_file"]},
                ToolCall("error-1", "read_file", {"path": "workspace/a.txt"}),
                ToolResult(
                    "error-1", "read_file", "", "completed", error="denied",
                ),
            ),
            (
                "unknown_side_effect",
                self._bundle(),
                {"read_file": WEB_TOOL_SPECS["read_file"]},
                ToolCall("unknown-1", "read_file", {"path": "workspace/a.txt"}),
                ToolResult(
                    "unknown-1", "read_file", "ok", side_effect_unknown=True,
                ),
            ),
            (
                "nonzero_exit",
                self._bundle(),
                {"read_file": WEB_TOOL_SPECS["read_file"]},
                ToolCall("exit-1", "read_file", {"path": "workspace/a.txt"}),
                ToolResult("exit-1", "read_file", "ok", exit_code=1),
            ),
            (
                "unauthorized_tool",
                self._bundle(),
                {"bash": WEB_TOOL_SPECS["bash"]},
                ToolCall("bash-1", "bash", {"command": "cat workspace/a.txt"}),
                ToolResult("bash-1", "bash", "ok"),
            ),
        )
        for name, bundle, specs, call, receipt in cases:
            with self.subTest(name=name):
                with TemporaryDirectory() as tmp:
                    session = _GoalRoutingSession()
                    session.workspace = Path(tmp)
                    session._runtime_tool_specs = specs
                    bridge = WebGoalTaskAdapter(
                        session, goal_id="goal-web", prompt="engineer prompt",
                        contract_bundle=bundle,
                    )
                    decision = bridge.handle_result(RunResult(
                        status=RunStatus.COMPLETED, messages=[], turns=1,
                        tool_calls=(call,), tool_results=(receipt,),
                    ))
                    if name in {"failed_status", "error"}:
                        self.assertEqual(decision.status, "failed")
                        self.assertEqual(decision.phase, "error")
                        self.assertEqual(decision.next_action, "recover")
                        self.assertEqual(decision.reason, "tool_failure")
                        self.assertTrue(decision.failure)
                        self.assertEqual(
                            decision.failure_classification, "TOOL_FAILURE")
                    else:
                        self.assertEqual(decision.status, "paused")
                        self.assertEqual(decision.phase, "verification")
                        self.assertEqual(decision.next_action, "verify")
                        self.assertEqual(decision.reason, "awaiting_verification")
                        self.assertIsNone(decision.binary_grade)

    def test_tool_failure_does_not_override_model_refusal_or_provider_filter(self):
        for kind in (
                ModelResponseErrorKind.MODEL_REFUSAL,
                ModelResponseErrorKind.PROVIDER_CONTENT_FILTER):
            with self.subTest(kind=kind.value):
                session = _GoalRoutingSession()
                bridge = WebGoalTaskAdapter(
                    session, goal_id="goal-safe-tool", prompt="prompt")
                decision = bridge.handle_result(RunResult(
                    status=RunStatus.BLOCKED, messages=[], turns=1,
                    tool_calls=(ToolCall(
                        "blocked-tool", "read_file", {"path": "workspace/a.txt"}),),
                    tool_results=(ToolResult(
                        "blocked-tool", "read_file", "", "failed",
                        error="provider blocked"),),
                    error_kind=kind,
                ))
                self.assertEqual(decision.status, "paused")
                self.assertEqual(decision.phase, "safety")
                self.assertEqual(decision.next_action, (
                    "report_refusal" if kind == ModelResponseErrorKind.MODEL_REFUSAL
                    else "report_provider_filter"))
                self.assertEqual(decision.failure_classification, kind.value)

    def test_auto_binary_grade_rejects_empty_mismatched_duplicate_and_extra_receipts(self):
        bundle = self._bundle()
        call = ToolCall("call-1", "read_file", {"path": "workspace/a.txt"})
        receipt = ToolResult("call-1", "read_file", "ok")
        second_call = ToolCall("call-2", "read_file", {"path": "workspace/a.txt"})
        cases = (
            ("empty", (), ()),
            ("mismatched_id", (call,), (ToolResult("call-2", "read_file", "ok"),)),
            ("mismatched_name", (call,), (ToolResult("call-1", "list_dir", "ok"),)),
            ("duplicate_call", (call, call), (receipt,)),
            ("duplicate_result", (call,), (receipt, receipt)),
            ("multi_mismatched_id", (call, second_call),
             (receipt, ToolResult("call-3", "read_file", "ok"))),
        )
        for name, calls, results in cases:
            with self.subTest(name=name):
                with TemporaryDirectory() as tmp:
                    session = _GoalRoutingSession()
                    session.workspace = Path(tmp)
                    session._runtime_tool_specs = {
                        "read_file": WEB_TOOL_SPECS["read_file"],
                        "list_dir": WEB_TOOL_SPECS["list_dir"],
                    }
                    bridge = WebGoalTaskAdapter(
                        session, goal_id="goal-web", prompt="engineer prompt",
                        contract_bundle=bundle,
                    )
                    decision = bridge.handle_result(RunResult(
                        status=RunStatus.COMPLETED, messages=[], turns=1,
                        tool_calls=calls, tool_results=results,
                    ))
                    self.assertEqual(decision.status, "paused")
                    self.assertEqual(decision.phase, "verification")
                    self.assertEqual(decision.next_action, "verify")
                    self.assertEqual(decision.reason, "awaiting_verification")
                    self.assertIsNone(decision.binary_grade)

    def test_auto_binary_grading_preserves_legacy_no_bundle_and_external_verifier_paths(self):
        with TemporaryDirectory() as tmp:
            no_bundle = _GoalRoutingSession()
            no_bundle.workspace = Path(tmp)
            no_bundle._runtime_tool_specs = {
                "read_file": WEB_TOOL_SPECS["read_file"],
            }
            call = ToolCall("legacy-1", "read_file", {"path": "workspace/a.txt"})
            receipt = ToolResult("legacy-1", "read_file", "ok")
            no_bundle_decision = WebGoalTaskAdapter(
                no_bundle, goal_id="goal-web", prompt="prompt",
            ).handle_result(RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=1,
                tool_calls=(call,), tool_results=(receipt,),
            ))
            self.assertEqual(no_bundle_decision.status, "paused")
            self.assertEqual(no_bundle_decision.reason, "awaiting_verification")

            external = _GoalRoutingSession()
            external.workspace = Path(tmp)
            external._runtime_tool_specs = {}
            external.goal_verifier = lambda result: {
                "verified": True, "evidence_refs": ["tool_success"],
            }
            external_decision = WebGoalTaskAdapter(
                external, goal_id="goal-web", prompt="prompt",
                contract_bundle=self._bundle(),
            ).handle_result(RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=1,
                tool_calls=(), tool_results=(),
            ))
            self.assertEqual(external_decision.status, "completed")
            self.assertTrue(external_decision.verified)
            self.assertEqual(external_decision.binary_grade.status, "accepted")

    def test_completed_engineer_batch_can_verify_parent_goal(self):
        with TemporaryDirectory() as tmp:
            session = _GoalRoutingSession()
            session.workspace = Path(tmp)
            bundle = self._bundle(required_evidence=("tool_success",))
            score = BinaryScore("exists", 1, ("tool_success",))
            grade = BinaryGrade.from_envelope(
                bundle.engineer_envelope, (score,), "automated_check")
            session.store = SimpleNamespace(list_engineer_batches=lambda _sid: [{
                "batch_id": "batch-complete",
                "goal_id": "goal-web",
                "status": "completed",
                "task_ids": [bundle.engineer_envelope.task_id],
                "bundle_set_hash": GoalContractBundleSet((bundle,)).bundle_set_hash,
                "children": [{
                    "child_id": "child-1", "task_id": bundle.engineer_envelope.task_id,
                    "generation": 1,
                    "envelope_hash": bundle.engineer_envelope.envelope_hash,
                    "status": "completed", "receipt_hash": "receipt-hash",
                    "receipt_authority": "oi_supervisor",
                    "grade": grade.to_dict(),
                }],
            }])
            seen = []
            session.engineer_batch_verifier = lambda projection: (
                seen.append(projection) or {
                    "verified": True,
                    "evidence_refs": ["engineer_batch:batch-complete"],
                })
            adapter = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="continue",
                contract_bundle=bundle)
            decision = adapter.handle_result(RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=1,
                tool_calls=(), tool_results=(),
            ))
            self.assertEqual(decision.status, "completed")
            self.assertTrue(decision.verified)
            self.assertIn("engineer_batch:batch-complete", decision.evidence_refs)
            self.assertEqual(seen[0]["goal_id"], "goal-web")
            self.assertEqual(seen[0]["batches"][0]["status"], "completed")
            self.assertNotIn("tool_output", json.dumps(seen[0]))

    def test_completed_engineer_batch_without_parent_verifier_stays_in_verification(self):
        with TemporaryDirectory() as tmp:
            session = _GoalRoutingSession()
            session.workspace = Path(tmp)
            bundle = self._bundle(required_evidence=("tool_success",))
            score = BinaryScore("exists", 1, ("tool_success",))
            grade = BinaryGrade.from_envelope(
                bundle.engineer_envelope, (score,), "automated_check")
            session.store = SimpleNamespace(list_engineer_batches=lambda _sid: [{
                "batch_id": "batch-complete-no-verifier",
                "goal_id": "goal-web", "status": "completed",
                "task_ids": [bundle.engineer_envelope.task_id], "bundle_set_hash": GoalContractBundleSet((bundle,)).bundle_set_hash,
                "children": [{
                    "child_id": "child-1", "task_id": bundle.engineer_envelope.task_id,
                    "generation": 1,
                    "envelope_hash": bundle.engineer_envelope.envelope_hash,
                    "status": "completed", "receipt_hash": "receipt-hash",
                    "receipt_authority": "oi_supervisor",
                    "grade": grade.to_dict(),
                }],
            }])
            decision = WebGoalTaskAdapter(
                session, goal_id="goal-web", prompt="continue",
                contract_bundle=bundle).handle_result(RunResult(
                    status=RunStatus.COMPLETED, messages=[], turns=1,
                    tool_calls=(), tool_results=(),
                ))
            self.assertEqual(decision.status, "paused")
            self.assertEqual(decision.reason, "awaiting_verification")

    def test_engineer_batch_verifier_rejects_unbound_evidence(self):
        session = _GoalRoutingSession()
        bundle = self._bundle(required_evidence=("tool_success",))
        score = BinaryScore("exists", 1, ("tool_success",))
        grade = BinaryGrade.from_envelope(
            bundle.engineer_envelope, (score,), "automated_check")
        session.store = SimpleNamespace(list_engineer_batches=lambda _sid: [{
            "batch_id": "batch-bound", "goal_id": "goal-web",
            "status": "completed", "task_ids": [bundle.engineer_envelope.task_id],
            "bundle_set_hash": GoalContractBundleSet((bundle,)).bundle_set_hash, "children": [{
                "child_id": "child-1", "task_id": bundle.engineer_envelope.task_id,
                "generation": 1,
                "envelope_hash": bundle.engineer_envelope.envelope_hash,
                "status": "completed",
                "receipt_hash": "receipt-hash", "receipt_authority": "oi_supervisor",
                "grade": grade.to_dict(),
            }],
        }])
        session.engineer_batch_verifier = lambda projection: {
            "verified": True, "evidence_refs": ["unbound:claim"],
        }
        decision = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="continue",
            contract_bundle=bundle).handle_result(RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=1,
                tool_calls=(), tool_results=(),
            ))
        self.assertEqual(decision.status, "paused")
        self.assertEqual(decision.reason, "awaiting_verification")

    def test_engineer_batch_verifier_rejects_grade_binding_tamper(self):
        session = _GoalRoutingSession()
        bundle = self._bundle(required_evidence=("tool_success",))
        score = BinaryScore("exists", 1, ("tool_success",))
        grade = BinaryGrade.from_envelope(
            bundle.engineer_envelope, (score,), "automated_check").to_dict()
        grade["task_id"] = "foreign-task"
        session.store = SimpleNamespace(list_engineer_batches=lambda _sid: [{
            "batch_id": "batch-tampered", "goal_id": "goal-web",
            "status": "completed", "task_ids": [bundle.engineer_envelope.task_id],
            "bundle_set_hash": GoalContractBundleSet((bundle,)).bundle_set_hash, "children": [{
                "child_id": "child-1", "task_id": bundle.engineer_envelope.task_id,
                "generation": 1,
                "envelope_hash": bundle.engineer_envelope.envelope_hash,
                "status": "completed", "receipt_hash": "receipt-hash",
                "receipt_authority": "oi_supervisor", "grade": grade,
            }],
        }])
        session.engineer_batch_verifier = lambda projection: {
            "verified": True, "evidence_refs": ["tool_success"],
        }
        decision = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="continue",
            contract_bundle=bundle).handle_result(RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=1,
                tool_calls=(), tool_results=(),
            ))
        self.assertEqual(decision.status, "paused")
        self.assertEqual(decision.reason, "awaiting_verification")

    def test_engineer_batch_verifier_rejects_all_binding_field_tampering(self):
        bundle = self._bundle(required_evidence=("tool_success",))
        base_grade = BinaryGrade.from_envelope(
            bundle.engineer_envelope,
            (BinaryScore("exists", 1, ("tool_success",)),),
            "automated_check").to_dict()
        for field in ("goal_id", "generation", "envelope_hash", "rubric_hash"):
            with self.subTest(field=field):
                session = _GoalRoutingSession()
                grade = dict(base_grade)
                child_generation = bundle.engineer_envelope.generation
                child_envelope_hash = bundle.engineer_envelope.envelope_hash
                if field == "goal_id":
                    grade[field] = "foreign-goal"
                elif field == "generation":
                    grade[field] = child_generation + 1
                elif field == "envelope_hash":
                    grade[field] = "f" * 64
                else:
                    grade[field] = "f" * 64
                session.store = SimpleNamespace(list_engineer_batches=lambda _sid: [{
                    "batch_id": "batch-tampered-fields", "goal_id": "goal-web",
                    "status": "completed",
                    "task_ids": [bundle.engineer_envelope.task_id],
                    "bundle_set_hash": GoalContractBundleSet((bundle,)).bundle_set_hash,
                    "children": [{
                        "child_id": "child-1",
                        "task_id": bundle.engineer_envelope.task_id,
                        "generation": child_generation,
                        "envelope_hash": child_envelope_hash,
                        "status": "completed", "receipt_hash": "receipt-hash",
                        "receipt_authority": "oi_supervisor", "grade": grade,
                    }],
                }])
                session.engineer_batch_verifier = lambda projection: {
                    "verified": True, "evidence_refs": ["tool_success"],
                }
                decision = WebGoalTaskAdapter(
                    session, goal_id="goal-web", prompt="continue",
                    contract_bundle=bundle).handle_result(RunResult(
                        status=RunStatus.COMPLETED, messages=[], turns=1,
                        tool_calls=(), tool_results=(),
                    ))
                self.assertEqual(decision.status, "paused")
                self.assertEqual(decision.reason, "awaiting_verification")

    def test_incomplete_engineer_batch_keeps_parent_in_verification(self):
        session = _GoalRoutingSession()
        bundle = self._bundle(required_evidence=("tool_success",))
        session.store = SimpleNamespace(list_engineer_batches=lambda _sid: [{
            "batch_id": "batch-incomplete", "goal_id": "goal-web",
            "status": "recovery_required", "task_ids": ["task-1"],
            "children": [{"child_id": "child-1", "task_id": "task-1",
                          "status": "needs_reconciliation"}],
        }])
        decision = WebGoalTaskAdapter(
            session, goal_id="goal-web", prompt="continue",
            contract_bundle=bundle).handle_result(RunResult(
                status=RunStatus.COMPLETED, messages=[], turns=1,
                tool_calls=(), tool_results=(),
            ))
        self.assertEqual(decision.status, "paused")
        self.assertEqual(decision.reason, "awaiting_verification")

    def test_goal_snapshot_and_runner_result_exclude_tool_output_and_model_self_evaluation(self):
        raw_tool_output = "RAW_TOOL_OUTPUT_SHOULD_NOT_BE_PROJECTED"
        model_self_evaluation = "MODEL_SELF_EVALUATION_SHOULD_NOT_BE_PROJECTED"
        bundle = self._bundle()
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False, goal_contract_bundle=bundle,
            )
            try:
                session._goal = {
                    "goal_id": "goal-web", "objective": "只读取授权文件",
                    "acceptance": "file exists", "status": "running",
                    "phase": "run", "next_action": "model_run",
                    "beat_count": 0, "generation": 1, "checkpoint_ref": "",
                    "evidence_refs": [], "owner": "", "run_id": "",
                    "reason": "", "can_resume": False, "execution": None,
                    "task_id": "", "task_status": "", "task_generation": None,
                    "contract_bound": True, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id, "last_grade": None,
                }
                bridge = WebGoalTaskAdapter(
                    session, goal_id="goal-web", prompt="prompt",
                    contract_bundle=bundle,
                )
                decision = bridge.handle_result(RunResult(
                    status=RunStatus.COMPLETED,
                    messages=[{"role": "assistant", "content": model_self_evaluation}],
                    turns=1,
                    tool_calls=(ToolCall(
                        "projection-1", "read_file", {"path": "workspace/a.txt"},
                    ),),
                    tool_results=(ToolResult(
                        "projection-1", "read_file", raw_tool_output,
                    ),),
                    run_id="run-projection",
                ))
                session._goal_runner_finished({
                    "status": decision.status, "phase": decision.phase,
                    "next_action": decision.next_action, "reason": decision.reason,
                    "evidence_refs": list(decision.evidence_refs),
                    "run_id": "run-projection",
                    "tool_output": raw_tool_output,
                    "model_self_evaluation": model_self_evaluation,
                })
                snapshot_text = json.dumps(
                    session.goal_snapshot(), ensure_ascii=False, sort_keys=True,
                )
                event = next(item for item in reversed(session.hub.snapshot())
                             if item["kind"] == "goal_runner_result")
                event_text = json.dumps(event, ensure_ascii=False, sort_keys=True)
                self.assertNotIn(raw_tool_output, snapshot_text)
                self.assertNotIn(model_self_evaluation, snapshot_text)
                self.assertNotIn(raw_tool_output, event_text)
                self.assertNotIn(model_self_evaluation, event_text)
            finally:
                session.close()

    def test_goal_safe_error_routes_accept_enum_or_string_without_recovery(self):
        routes = (
            (ModelResponseErrorKind.MODEL_REFUSAL, RunStatus.BLOCKED,
             "safety", "report_refusal"),
            (ModelResponseErrorKind.PROVIDER_CONTENT_FILTER, RunStatus.BLOCKED,
             "safety", "report_provider_filter"),
            (ModelResponseErrorKind.INCOMPLETE_REASONING, RunStatus.INCOMPLETE,
             "incomplete", "review_or_retry"),
        )
        for kind, status, phase, next_action in routes:
            for raw_kind in (kind, kind.value):
                with self.subTest(kind=kind.value, raw_type=type(raw_kind).__name__):
                    session = _GoalRoutingSession()
                    bridge = WebGoalTaskAdapter(
                        session, goal_id="goal-safe", prompt="prompt")
                    bridge._last_run_id = "run-safe"
                    result = RunResult(
                        status=status, messages=[], turns=1,
                        tool_calls=(), tool_results=(),
                        error="raw model text must not be routed",
                        error_kind=raw_kind,
                    )

                    decision = bridge.handle_result(result)

                    self.assertTrue(decision.stop)
                    self.assertEqual(decision.status, "paused")
                    self.assertEqual(decision.phase, phase)
                    self.assertEqual(decision.next_action, next_action)
                    self.assertEqual(decision.reason, kind.value)
                    self.assertFalse(decision.failure)
                    self.assertEqual(session.adapter.model_switches, 0)
                    self.assertEqual(session.adapter.retry_calls, 0)
                    event = session.hub.events[-1]
                    self.assertEqual(event["kind"], "run_finished")
                    self.assertEqual(event["error_kind"], kind.value)
                    self.assertEqual(event["classification"], kind.value)
                    self.assertEqual(event["route_action"], next_action)
                    self.assertEqual(event["error"], kind.value)
                    self.assertNotIn("raw model text", json.dumps(event))

    def test_goal_incomplete_status_without_error_kind_uses_safe_route(self):
        session = _GoalRoutingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-incomplete-status", prompt="prompt")
        bridge._last_run_id = "run-incomplete-status"
        decision = bridge.handle_result(RunResult(
            status=RunStatus.INCOMPLETE, messages=[], turns=1,
            tool_calls=(), tool_results=(), error="length", error_kind="",
        ))

        self.assertTrue(decision.stop)
        self.assertEqual(decision.status, "paused")
        self.assertEqual(decision.phase, "incomplete")
        self.assertEqual(decision.next_action, "review_or_retry")
        self.assertEqual(decision.reason, "INCOMPLETE_REASONING")
        self.assertFalse(decision.failure)
        event = session.hub.events[-1]
        self.assertEqual(event["status"], RunStatus.INCOMPLETE.value)
        self.assertEqual(event["error_kind"], "INCOMPLETE_REASONING")
        self.assertEqual(event["classification"], "INCOMPLETE_REASONING")
        self.assertEqual(event["route_action"], "review_or_retry")

    def test_goal_recover_restarts_second_generation_after_incomplete_run(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "goal-incomplete-recover",
                    "objective": "objective", "acceptance": "acceptance",
                    "status": "running", "phase": "run",
                    "next_action": "model_run", "generation": 1,
                    "can_resume": False, "reason": "", "run_id": "",
                    "checkpoint_ref": "", "evidence_refs": [],
                    "owner": "user", "execution": {},
                }
                session._goal_runner_finished({
                    "status": "paused", "phase": "incomplete",
                    "next_action": "review_or_retry",
                    "reason": "INCOMPLETE_REASONING",
                    "classification": "INCOMPLETE_REASONING",
                    "route_action": "review_or_retry",
                    "run_id": "run-incomplete", "task_status": "failed",
                    "generation": 1,
                })
                first = session.goal_snapshot()["goal"]
                self.assertEqual(first["status"], "paused")
                self.assertEqual(first["phase"], "incomplete")
                self.assertEqual(first["next_action"], "review_or_retry")
                with patch.object(session, "recover_session", return_value={
                        "ok": False, "error": "nothing to recover",
                        "recovery": {"can_recover": False}}), \
                     patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as start:
                    recovered = session.goal_action({
                        "action": "recover", "owner": "incomplete-test",
                    })
                self.assertTrue(recovered["ok"])
                start.assert_called_once_with("objective", resume=True)
                final = session.goal_snapshot()["goal"]
                self.assertEqual(final["generation"], 2)
                self.assertEqual(final["status"], "running")
                self.assertEqual(final["phase"], "recovery")
            finally:
                session.close()

    def test_goal_safe_error_routes_precede_completed_status(self):
        routes = (
            (ModelResponseErrorKind.MODEL_REFUSAL, "safety", "report_refusal"),
            (ModelResponseErrorKind.PROVIDER_CONTENT_FILTER,
             "safety", "report_provider_filter"),
            (ModelResponseErrorKind.INCOMPLETE_REASONING,
             "incomplete", "review_or_retry"),
        )
        for kind, phase, next_action in routes:
            for raw_kind in (kind, kind.value):
                with self.subTest(kind=kind.value, raw_type=type(raw_kind).__name__):
                    session = _GoalRoutingSession()
                    bridge = WebGoalTaskAdapter(
                        session, goal_id="goal-safe-completed", prompt="prompt")
                    bridge._last_run_id = "run-safe-completed"
                    result = RunResult(
                        status=RunStatus.COMPLETED, messages=[], turns=1,
                        tool_calls=(), tool_results=(), error="",
                        error_kind=raw_kind,
                    )

                    decision = bridge.handle_result(result)

                    self.assertEqual(decision.status, "paused")
                    self.assertEqual(decision.phase, phase)
                    self.assertEqual(decision.next_action, next_action)
                    self.assertEqual(decision.reason, kind.value)
                    self.assertFalse(decision.failure)
                    self.assertEqual(
                        decision.failure_classification, kind.value)
                    event = session.hub.events[-1]
                    self.assertEqual(event["classification"], kind.value)
                    self.assertEqual(event["route_action"], next_action)
                    self.assertEqual(event["error"], kind.value)

    def test_goal_transport_error_records_classification_and_empty_route_fields(self):
        session = _GoalRoutingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-transport", prompt="prompt")
        bridge._last_run_id = "run-transport"
        result = RunResult(
            status=RunStatus.MODEL_ERROR, messages=[], turns=2,
            tool_calls=(), tool_results=(), error="transport unavailable",
            error_kind="TRANSPORT_ERROR", input_tokens=3, output_tokens=4,
        )

        decision = bridge.handle_result(result)

        self.assertTrue(decision.stop)
        self.assertEqual(decision.status, "failed")
        self.assertEqual(decision.phase, "error")
        self.assertEqual(decision.next_action, "recover")
        self.assertEqual(decision.reason, "transport unavailable")
        self.assertTrue(decision.failure)
        self.assertEqual(
            decision.failure_classification, "TRANSPORT_ERROR")
        event = session.hub.events[-1]
        self.assertEqual(event["status"], RunStatus.MODEL_ERROR.value)
        self.assertEqual(event["run_id"], "run-transport")
        self.assertEqual(event["goal_id"], "goal-transport")
        self.assertEqual(event["turns"], 2)
        self.assertEqual(event["input_tokens"], 3)
        self.assertEqual(event["output_tokens"], 4)
        self.assertIn("seconds", event)
        self.assertEqual(event["error"], "transport unavailable")
        self.assertEqual(event["error_kind"], "TRANSPORT_ERROR")
        self.assertEqual(event["classification"], "TRANSPORT_ERROR")
        self.assertEqual(event["route_action"], "")
        self.assertEqual(session.last_run["classification"], "TRANSPORT_ERROR")
        self.assertEqual(session.last_run["route_action"], "")
        self.assertEqual(session.adapter.model_switches, 0)
        self.assertEqual(session.adapter.retry_calls, 0)

    def test_goal_format_error_records_classification_without_routing(self):
        session = _GoalRoutingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-format", prompt="prompt")
        bridge._last_run_id = "run-format"
        result = RunResult(
            status=RunStatus.MODEL_ERROR, messages=[], turns=1,
            tool_calls=(), tool_results=(), error="invalid response format",
            error_kind="FORMAT_ERROR",
        )

        decision = bridge.handle_result(result)

        self.assertTrue(decision.failure)
        self.assertEqual(decision.status, "failed")
        self.assertEqual(decision.next_action, "recover")
        self.assertEqual(decision.failure_classification, "FORMAT_ERROR")
        event = session.hub.events[-1]
        self.assertEqual(event["error_kind"], "FORMAT_ERROR")
        self.assertEqual(event["classification"], "FORMAT_ERROR")
        self.assertEqual(event["route_action"], "")
        self.assertEqual(session.last_run["classification"], "FORMAT_ERROR")
        self.assertEqual(session.last_run["route_action"], "")
        self.assertEqual(session.adapter.model_switches, 0)
        self.assertEqual(session.adapter.retry_calls, 0)

    def test_goal_transport_and_format_runtime_error_kinds_normalize_without_routing(self):
        cases = (
            ("connection", "TRANSPORT_ERROR", "TRANSPORT_ERROR"),
            ("timeout", "TRANSPORT_ERROR", "TRANSPORT_ERROR"),
            ("server", "TRANSPORT_ERROR", "TRANSPORT_ERROR"),
            ("protocol", "FORMAT_ERROR", "FORMAT_ERROR"),
            ("authentication", "authentication", "UNKNOWN_ERROR"),
            ("context_window", "context_window", "UNKNOWN_ERROR"),
            ("budget", "budget", "UNKNOWN_ERROR"),
            ("unknown", "unknown", "UNKNOWN_ERROR"),
            ("incomplete_response", "incomplete_response", "UNKNOWN_ERROR"),
            ("TOOL_FAILURE", "TOOL_FAILURE", "TOOL_FAILURE"),
        )
        for error_kind, classification, failure_classification in cases:
            with self.subTest(error_kind=error_kind):
                session = _GoalRoutingSession()
                bridge = WebGoalTaskAdapter(
                    session, goal_id=f"goal-{error_kind}", prompt="prompt")
                bridge._last_run_id = f"run-{error_kind}"
                result = RunResult(
                    status=RunStatus.MODEL_ERROR, messages=[], turns=1,
                    tool_calls=(), tool_results=(), error="runtime failure",
                    error_kind=error_kind,
                )

                decision = bridge.handle_result(result)

                self.assertTrue(decision.stop)
                self.assertTrue(decision.failure)
                self.assertEqual(decision.status, "failed")
                self.assertEqual(decision.phase, "error")
                self.assertEqual(decision.next_action, "recover")
                self.assertEqual(
                    decision.failure_classification,
                    failure_classification,
                )
                event = session.hub.events[-1]
                self.assertEqual(event["status"], RunStatus.MODEL_ERROR.value)
                self.assertEqual(event["error_kind"], error_kind)
                self.assertEqual(event["classification"], classification)
                self.assertEqual(event["route_action"], "")
                self.assertEqual(session.last_run["classification"], classification)
                self.assertEqual(session.last_run["route_action"], "")

    def test_goal_provider_capacity_errors_pause_without_retry_or_replan(self):
        for error_kind in ("rate_limit", "quota_exhausted"):
            with self.subTest(error_kind=error_kind):
                session = _GoalRoutingSession()
                bridge = WebGoalTaskAdapter(
                    session, goal_id=f"goal-{error_kind}", prompt="prompt")
                bridge._last_run_id = f"run-{error_kind}"
                decision = bridge.handle_result(RunResult(
                    status=RunStatus.MODEL_ERROR, messages=[], turns=1,
                    tool_calls=(), tool_results=(),
                    error="provider capacity unavailable",
                    error_kind=error_kind,
                ))

                self.assertTrue(decision.stop)
                self.assertEqual(decision.status, "paused")
                self.assertEqual(decision.phase, "provider_capacity")
                self.assertEqual(
                    decision.next_action, "wait_for_provider_capacity")
                self.assertEqual(decision.reason, error_kind)
                self.assertFalse(decision.failure)
                self.assertEqual(
                    decision.failure_classification, "PROVIDER_CAPACITY")
                self.assertEqual(session.adapter.model_switches, 0)
                self.assertEqual(session.adapter.retry_calls, 0)

                event = session.hub.events[-1]
                self.assertEqual(event["kind"], "run_finished")
                self.assertEqual(event["error_kind"], error_kind)
                self.assertEqual(
                    event["classification"], "PROVIDER_CAPACITY")
                self.assertEqual(
                    event["route_action"], "wait_for_provider_capacity")
                self.assertEqual(
                    session.last_run["classification"], "PROVIDER_CAPACITY")
                self.assertEqual(
                    session.last_run["route_action"],
                    "wait_for_provider_capacity")

    def test_goal_bridge_marks_runtime_budget_exhaustion(self):
        session = _GoalRoutingSession()
        bridge = WebGoalTaskAdapter(
            session, goal_id="goal-budget", prompt="prompt")
        bridge._last_run_id = "run-budget"
        result = RunResult(
            status=RunStatus.BUDGET_EXCEEDED, messages=[], turns=1,
            tool_calls=(), tool_results=(), error="model_tokens",
        )

        decision = bridge.handle_result(result)

        self.assertEqual(decision.status, "budget_exhausted")
        self.assertEqual(
            decision.failure_classification, "BUDGET_EXCEEDED")

    def test_persistent_goal_runner_preserves_safe_and_verification_pauses(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False)
            try:
                session._goal = {
                    "goal_id": "goal-safe", "objective": "objective",
                    "acceptance": "acceptance", "status": "running",
                    "phase": "run", "next_action": "await_model",
                    "beat_count": 0, "generation": 1, "checkpoint_ref": "",
                    "evidence_refs": [], "owner": "user", "run_id": "",
                    "reason": "", "can_resume": False, "execution": None,
                    "task_id": "", "task_status": "", "task_generation": None,
                    "contract_bound": False, "intent_hash": "",
                    "envelope_hash": "", "handoff_id": "", "last_grade": None,
                }
                session.last_run = {
                    "classification": "MODEL_REFUSAL",
                    "route_action": "report_refusal",
                }
                session._goal_runner_finished({
                    "status": "paused", "phase": "safety",
                    "next_action": "report_provider_filter",
                    "reason": "PROVIDER_CONTENT_FILTER",
                })
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["phase"], "safety")
                self.assertEqual(goal["next_action"], "report_provider_filter")
                self.assertEqual(goal["reason"], "PROVIDER_CONTENT_FILTER")
                self.assertEqual(
                    goal["failure_classification"], "PROVIDER_CONTENT_FILTER")
                event = next(
                    event for event in reversed(session.hub.snapshot())
                    if event["kind"] == "goal_runner_result")
                self.assertEqual(
                    event["result"]["classification"],
                    "PROVIDER_CONTENT_FILTER")
                self.assertEqual(
                    event["result"]["route_action"],
                    "report_provider_filter")

                session._goal_runner_finished({
                    "status": "paused", "phase": "safety",
                    "next_action": "report_refusal", "reason": "MODEL_REFUSAL",
                    "classification": "MODEL_REFUSAL",
                    "route_action": "report_refusal", "task_id": "task-safe",
                    "task_status": "running", "generation": 1,
                })
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["phase"], "safety")
                self.assertEqual(goal["next_action"], "report_refusal")
                self.assertEqual(goal["reason"], "MODEL_REFUSAL")
                self.assertEqual(
                    goal["failure_classification"], "MODEL_REFUSAL")
                event = next(
                    event for event in reversed(session.hub.snapshot())
                    if event["kind"] == "goal_runner_result")
                self.assertEqual(event["result"]["classification"], "MODEL_REFUSAL")
                self.assertEqual(event["result"]["route_action"], "report_refusal")
                self.assertEqual(event["result"]["phase"], "safety")
                self.assertEqual(event["result"]["next_action"], "report_refusal")

                session._goal_runner_finished({
                    "status": "paused", "reason": "authorized_scope_required",
                    "classification": "MISSING_AUTHORIZATION",
                    "route_action": "request_authorization",
                })
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["phase"], "authorization")
                self.assertEqual(goal["next_action"], "request_authorization")
                self.assertEqual(
                    goal["failure_classification"], "MISSING_AUTHORIZATION")
                event = next(
                    event for event in reversed(session.hub.snapshot())
                    if event["kind"] == "goal_runner_result")
                self.assertEqual(event["result"]["classification"],
                                 "MISSING_AUTHORIZATION")
                self.assertEqual(event["result"]["phase"], "authorization")

                session._goal_runner_finished({
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "reason": "awaiting_verification",
                    "classification": "", "route_action": "",
                })
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["phase"], "verification")
                self.assertEqual(goal["next_action"], "verify")
                self.assertEqual(goal["reason"], "awaiting_verification")
                self.assertEqual(goal["failure_classification"], "")
            finally:
                session.close()

    def test_provider_capacity_goal_projection_and_durable_state_round_trip(self):
        goal_id = "goal-provider-capacity"
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id=goal_id)
            try:
                session._goal = {
                    "goal_id": goal_id,
                    "objective": "objective",
                    "acceptance": "acceptance",
                    "status": "running",
                    "phase": "run",
                    "next_action": "await_model",
                    "beat_count": 0,
                    "generation": 1,
                    "checkpoint_ref": "",
                    "evidence_refs": [],
                    "owner": "user",
                    "run_id": "",
                    "reason": "",
                    "can_resume": False,
                    "execution": {},
                    "task_id": "provider-capacity-task",
                    "task_status": "running",
                    "task_generation": 1,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                initial_state = GoalState(
                    status="running",
                    goal_id=goal_id,
                    objective="objective",
                    acceptance="acceptance",
                    phase="run",
                    next_action="await_model",
                    task_id="provider-capacity-task",
                    task_generation=1,
                    revision=1,
                )
                session.store.create_task_with_goal_snapshot(
                    session.session_id,
                    "provider-capacity-task",
                    WebGoalTaskAdapter.request_id_for(
                        session.session_id, goal_id, 1,
                        "provider-capacity-task"),
                    {"max_tokens": 4096, "max_beats": 8},
                    initial_state.to_dict(),
                    status="running",
                    checkpoint_ref="",
                )
                with session.lock:
                    self.assertTrue(session._persist_goal_locked())

                session._goal_runner_finished({
                    "status": "paused",
                    "phase": "provider_capacity",
                    "next_action": "wait_for_provider_capacity",
                    "reason": "rate_limit",
                    "classification": "PROVIDER_CAPACITY",
                    "failure_classification": "PROVIDER_CAPACITY",
                    "route_action": "wait_for_provider_capacity",
                    "run_id": "run-provider-capacity",
                    "generation": 1,
                    "task_id": "provider-capacity-task",
                    "task_status": "running",
                })
                with session.lock:
                    self.assertTrue(session._persist_goal_locked())
                projected = session.goal_snapshot()["goal"]
                self.assertEqual(projected["status"], "paused")
                self.assertEqual(projected["phase"], "provider_capacity")
                self.assertEqual(
                    projected["next_action"], "wait_for_provider_capacity")
                self.assertEqual(
                    projected["failure_classification"], "PROVIDER_CAPACITY")
                event = next(
                    event for event in reversed(session.hub.snapshot())
                    if event["kind"] == "goal_runner_result")
                self.assertEqual(
                    event["result"]["classification"], "PROVIDER_CAPACITY")
                self.assertEqual(
                    event["result"]["route_action"],
                    "wait_for_provider_capacity")

                durable = GoalState(
                    status="paused",
                    goal_id=goal_id,
                    objective="objective",
                    acceptance="acceptance",
                    phase="provider_capacity",
                    next_action="wait_for_provider_capacity",
                    reason="rate_limit",
                    failure_classification="PROVIDER_CAPACITY",
                    task_id="provider-capacity-task",
                    task_generation=1,
                    revision=1,
                )
                state_path = session.journal_dir / "goal-state.json"
                state_path.write_text(
                    json.dumps(durable.to_dict(), ensure_ascii=False),
                    encoding="utf-8")
                loaded = session._load_goal_snapshot()
                self.assertIsNotNone(loaded)
                self.assertEqual(
                    loaded["failure_classification"], "PROVIDER_CAPACITY")
                self.assertEqual(loaded["phase"], "provider_capacity")
                self.assertEqual(
                    loaded["next_action"], "wait_for_provider_capacity")
                self.assertEqual(
                    GoalState.from_dict(json.loads(
                        state_path.read_text(encoding="utf-8")
                    )).failure_classification,
                    "PROVIDER_CAPACITY",
                )
            finally:
                session.close()

            restored = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id=goal_id)
            try:
                restored_goal = restored.goal_snapshot()["goal"]
                self.assertEqual(
                    restored_goal["failure_classification"], "PROVIDER_CAPACITY")
                self.assertEqual(restored_goal["phase"], "provider_capacity")
                self.assertEqual(
                    restored_goal["next_action"], "wait_for_provider_capacity")
                self.assertEqual(
                    restored._load_goal_snapshot()["failure_classification"],
                    "PROVIDER_CAPACITY")
            finally:
                restored.close()

    def test_goal_failure_classification_trusts_only_matching_durable_state(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id="goal-classification-trust")
            try:
                session._goal = {
                    "goal_id": "goal-classification-trust",
                    "objective": "objective", "acceptance": "acceptance",
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "generation": 1,
                    "beat_count": 0, "can_resume": True, "reason": "",
                    "execution": {},
                }
                with session.lock:
                    self.assertTrue(session._persist_goal_locked())
                projection = json.loads(
                    session._goal_path().read_text(encoding="utf-8"))
                projection["goal"]["failure_classification"] = "MODEL_REFUSAL"
                session._goal_path().write_text(
                    json.dumps(projection), encoding="utf-8")
            finally:
                session.close()

            restored = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id="goal-classification-trust")
            try:
                self.assertEqual(
                    restored.goal_snapshot()["goal"]["failure_classification"],
                    "",
                )
                durable_path = restored.journal_dir / "goal-state.json"
                durable_path.write_text(json.dumps({
                    "goal_id": "goal-classification-trust",
                    "failure_classification": "TRANSPORT_ERROR",
                }), encoding="utf-8")
                loaded = restored._load_goal_snapshot()
                self.assertEqual(
                    loaded["failure_classification"], "TRANSPORT_ERROR")

                durable_path.write_text(json.dumps({
                    "goal_id": "goal-classification-trust",
                    "failure_classification": "transport_error",
                }), encoding="utf-8")
                loaded = restored._load_goal_snapshot()
                self.assertEqual(loaded["failure_classification"], "")
            finally:
                restored.close()

    def test_goal_runner_normalizes_illegal_refusal_routes(self):
        cases = (
            ("MODEL_REFUSAL", "report_refusal"),
            ("PROVIDER_CONTENT_FILTER", "report_provider_filter"),
        )
        for classification, expected_route in cases:
            with self.subTest(classification=classification):
                with TemporaryDirectory() as tmp:
                    session = ChatSession(
                        Path(tmp), adapter=_FakeModel(),
                        executor=_FakeExecutor(), use_journal=False)
                    try:
                        session._goal = {
                            "goal_id": f"goal-{classification.lower()}",
                            "objective": "objective", "acceptance": "acceptance",
                            "status": "running", "phase": "run",
                            "next_action": "model_run", "beat_count": 0,
                            "generation": 1, "checkpoint_ref": "",
                            "evidence_refs": [], "owner": "advisor", "run_id": "",
                            "reason": "", "can_resume": False, "execution": None,
                            "task_id": "", "task_status": "",
                            "task_generation": None, "contract_bound": False,
                            "intent_hash": "", "envelope_hash": "",
                            "handoff_id": "", "last_grade": None,
                        }
                        session._goal_runner_finished({
                            "status": "paused", "phase": "incomplete",
                            "next_action": "review_or_retry",
                            "reason": classification,
                            "classification": classification,
                            "route_action": "review_or_retry",
                        })
                        goal = session.goal_snapshot()["goal"]
                        self.assertEqual(goal["status"], "paused")
                        self.assertEqual(goal["phase"], "safety")
                        self.assertEqual(goal["next_action"], expected_route)
                        event = next(
                            item for item in reversed(session.hub.snapshot())
                            if item["kind"] == "goal_runner_result")
                        self.assertEqual(event["result"]["phase"], "safety")
                        self.assertEqual(event["result"]["next_action"], expected_route)
                        self.assertEqual(event["result"]["route_action"], expected_route)
                    finally:
                        session.close()

    def test_budget_snapshot_reason_survives_projection_reconciliation(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                task_id = "task-budget-recovery"
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:goal-budget-recovery",
                    {"max_tokens": 12000}, status="queued")
                durable = GoalState(
                    status="paused", goal_id="goal-budget-recovery",
                    objective="resume safely", acceptance="budget is known",
                    phase="recovery", next_action="recover",
                    task_id=task_id, task_generation=1)
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(durable.to_dict(), ensure_ascii=False),
                    encoding="utf-8")
                session._goal = {
                    "goal_id": "goal-budget-recovery",
                    "objective": "resume safely", "acceptance": "budget is known",
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile", "reason": "budget_snapshot_missing",
                    "can_resume": False, "beat_count": 0, "generation": 1,
                    "checkpoint_ref": "", "evidence_refs": [], "owner": "recovery",
                    "run_id": "", "task_id": task_id, "task_status": "queued",
                    "task_generation": 1, "contract_bound": False,
                    "intent_hash": "", "envelope_hash": "", "handoff_id": "",
                    "last_grade": None,
                }
                session._persist_goal_locked()
                session._reconcile_goal_projection()
                self.assertEqual(
                    session.goal_snapshot()["goal"]["reason"],
                    "budget_snapshot_missing")
            finally:
                session.close()

    def test_bundle_grade_and_evidence_survive_web_session_restart(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            bundle = self._bundle()
            first = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier=lambda result: {
                    "verified": True, "evidence_refs": ["tool_success"],
                },
            )
            try:
                result = first.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                self.assertTrue(result["ok"])
                _wait_idle(first)
            finally:
                first.close()
            second = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                snapshot = second.goal_snapshot()["goal"]
                self.assertEqual(snapshot["status"], "completed")
                self.assertEqual(snapshot["evidence_refs"], ["tool_success"])
                self.assertEqual(snapshot["last_grade"]["status"], "accepted")
            finally:
                second.close()

    def test_web_goal_projection_rejects_foreign_grade(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            bundle = self._bundle()
            foreign_bundle = self._bundle(task_id="foreign-task")
            first = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                result = first.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                self.assertTrue(result["ok"])
                _wait_idle(first)
            finally:
                first.close()

            durable_path = workspace / "journal" / "goal-state.json"
            durable = json.loads(durable_path.read_text(encoding="utf-8"))
            self.assertIsNone(durable.get("last_grade"))
            foreign_grade = BinaryGrade.from_envelope(
                foreign_bundle.engineer_envelope,
                (BinaryScore("exists", 1, ("tool_success",)),),
                "advisor",
            )
            projection_path = workspace / "journal" / "goal.json"
            projection = json.loads(projection_path.read_text(encoding="utf-8"))
            projection["goal"]["last_grade"] = foreign_grade.to_dict()
            projection_path.write_text(
                json.dumps(projection, ensure_ascii=False), encoding="utf-8")

            second = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                snapshot = second.goal_snapshot()["goal"]
                self.assertIsNone(snapshot["last_grade"])
                self.assertEqual(snapshot["status"], "needs_reconciliation")
                self.assertEqual(snapshot["phase"], "reconciliation")
                self.assertEqual(snapshot["reason"], "invalid binary grade")
            finally:
                second.close()

    def test_web_goal_projection_rejects_foreign_grade_only_in_durable_state(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            bundle = self._bundle()
            foreign_bundle = self._bundle(task_id="foreign-task")
            first = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                result = first.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                self.assertTrue(result["ok"])
                _wait_idle(first)
            finally:
                first.close()

            foreign_grade = BinaryGrade.from_envelope(
                foreign_bundle.engineer_envelope,
                (BinaryScore("exists", 1, ("tool_success",)),),
                "advisor",
            )
            state_path = workspace / "journal" / "goal-state.json"
            durable = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIsNone(durable.get("last_grade"))
            durable["last_grade"] = foreign_grade.to_dict()
            durable["status"] = "completed"
            state_path.write_text(
                json.dumps(durable, ensure_ascii=False), encoding="utf-8")

            projection_path = workspace / "journal" / "goal.json"
            projection = json.loads(projection_path.read_text(encoding="utf-8"))
            self.assertIsNone(projection["goal"].get("last_grade"))

            second = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                snapshot = second.goal_snapshot()["goal"]
                self.assertIsNone(snapshot["last_grade"])
                self.assertEqual(snapshot["status"], "needs_reconciliation")
                self.assertEqual(snapshot["phase"], "reconciliation")
                self.assertEqual(snapshot["reason"], "invalid binary grade")
            finally:
                second.close()

    def test_corrupt_persisted_grade_fails_closed(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            bundle = self._bundle()
            first = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier=lambda result: {
                    "verified": True, "evidence_refs": ["tool_success"],
                },
            )
            try:
                first.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                _wait_idle(first)
            finally:
                first.close()
            state_path = workspace / "journal" / "goal-state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["last_grade"] = {"status": "accepted"}
            state_path.write_text(json.dumps(state), encoding="utf-8")
            second = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                snapshot = second.goal_snapshot()["goal"]
                self.assertEqual(snapshot["status"], "needs_reconciliation")
                self.assertIsNone(snapshot["last_grade"])
            finally:
                second.close()

    def test_corrupt_durable_goal_state_fails_closed(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            bundle = self._bundle()
            first = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier=lambda result: {
                    "verified": True, "evidence_refs": ["tool_success"],
                },
            )
            try:
                first.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                _wait_idle(first)
            finally:
                first.close()
            (workspace / "journal" / "goal-state.json").write_text(
                "{broken", encoding="utf-8")
            second = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                snapshot = second.goal_snapshot()["goal"]
                self.assertEqual(snapshot["status"], "needs_reconciliation")
                self.assertFalse(snapshot["can_resume"])
            finally:
                second.close()

    def test_bundle_goal_id_mismatch_is_refused_before_runner_start(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=self._bundle(),
            )
            try:
                result = session.goal_action({
                    "action": "start", "goal_id": "different-goal",
                    "objective": "objective", "acceptance": "acceptance",
                    "prompt": "Respond with exactly READY",
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "start_refused")
                self.assertEqual(session.goal_snapshot()["goal"]["status"], "blocked")
            finally:
                session.close()

    def test_bundle_objective_mismatch_is_refused_before_runner_start(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=self._bundle(),
            )
            try:
                result = session.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "different objective", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "start_refused")
            finally:
                session.close()

    def test_contract_bundle_task_id_comes_from_envelope(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=self._bundle(task_id="other-task"),
            )
            try:
                result = session.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                self.assertTrue(result["ok"])
                self.assertEqual(session._goal_adapter.task_id, "other-task")
                _wait_idle(session)
            finally:
                session.close()

    def test_contract_bound_engineer_rejects_steer_injection(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=self._bundle(),
            )
            try:
                result = session.add_steer("GLOBAL GOAL OVERRIDE")
                self.assertFalse(result["ok"])
                self.assertEqual(session.steers, [])
                messages = [{"role": "system", "content": "sparse"}]
                session._before_model(messages)
                self.assertEqual(messages, [{"role": "system", "content": "sparse"}])
            finally:
                session.close()

    def test_contract_bound_goal_restart_without_bundle_stops_at_reconciliation(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            first = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=self._bundle(),
            )
            try:
                result = first.goal_action({
                    "action": "start", "goal_id": "goal-web",
                    "objective": "只读取授权文件", "acceptance": "file exists",
                    "prompt": "Respond with exactly READY",
                })
                self.assertTrue(result["ok"])
                _wait_idle(first)
            finally:
                first.close()
            projection = workspace / "journal" / "goal.json"
            payload = json.loads(projection.read_text(encoding="utf-8"))
            payload["goal"]["contract_bound"] = False
            payload["goal"]["intent_hash"] = ""
            payload["goal"]["envelope_hash"] = ""
            payload["goal"]["handoff_id"] = ""
            projection.write_text(json.dumps(payload), encoding="utf-8")
            second = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor(),
            )
            try:
                snapshot = second.goal_snapshot()["goal"]
                self.assertEqual(snapshot["status"], "needs_reconciliation")
                self.assertEqual(snapshot["next_action"], "reinject_contract_bundle")
                self.assertFalse(snapshot["can_resume"])
                self.assertEqual(
                    second.goal_action({"action": "resume", "message": "continue"})[
                        "error_code"],
                    "contract_bundle_required",
                )
                self.assertEqual(
                    second.goal_action({"action": "recover"})["error_code"],
                    "contract_bundle_required",
                )
                self.assertEqual(
                    second.approve("run", "call")["error_code"],
                    "contract_bundle_required",
                )
            finally:
                second.close()

    def test_goal_execution_projection_is_secret_free_and_recoverable(self):
        profile = PromptProfile(
            prompt_id="model_prompt.deepseek.structured",
            prompt_version="1",
            model_id="svip-model",
            task_types=("web_goal",),
            template_sha256="0" * 64,
        )
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor(),
                                  prompt_profile=profile)
            try:
                result = session.goal_action({
                    "action": "start", "objective": "objective",
                    "acceptance": "acceptance", "budget": {
                        "max_tokens": 128, "max_attempts": 2,
                    },
                })
                self.assertTrue(result["ok"])
                execution = result["goal"]["execution"]
                self.assertEqual(execution["profile_status"], "configured")
                self.assertEqual(execution["prompt_profile"], profile.to_dict())
                self.assertEqual(execution["budget"], {
                    "max_tokens": 128, "max_attempts": 2})
                self.assertTrue(execution["budget_enforced"])
                goal_json = (Path(tmp) / "journal" / "goal.json").read_text(
                    encoding="utf-8")
                self.assertNotIn("api_key", goal_json)
                self.assertNotIn("svip-secret", goal_json)
            finally:
                session.close()

    def test_goal_revise_budget_validates_fields_state_and_growth(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "goal-budget-validation",
                    "objective": "continue objective",
                    "acceptance": "acceptance",
                    "status": "budget_exceeded",
                    "generation": 1,
                    "run_id": "run-old",
                    "task_id": "budget-history-task",
                    "execution": {
                        "budget": {"max_tokens": 10, "max_attempts": 2},
                    },
                }
                cases = (
                    ({"action": "revise_budget", "extra": True},
                     "invalid_budget_revision_request"),
                    ({"action": "revise_budget", "budget": {}},
                     "invalid_budget_revision_request"),
                    ({"action": "revise_budget",
                      "budget": {"max_tokens": 10}},
                     "budget_revision_growth_required"),
                )
                for payload, code in cases:
                    with self.subTest(payload=payload):
                        result = session.goal_action(payload)
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["error_code"], code)

                session.busy = True
                result = session.goal_action({
                    "action": "revise_budget",
                    "budget": {"max_tokens": 20},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "busy")
                session.busy = False
                session._goal["status"] = "paused"
                result = session.goal_action({
                    "action": "revise_budget",
                    "budget": {"max_tokens": 20},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "budget_revision_not_allowed")
            finally:
                session.close()

    def test_goal_revise_budget_records_revision_hash_and_bounded_history(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session.store.create_task(
                    session.session_id, "budget-history-task",
                    f"web-goal-request:{session.session_id}:goal-budget-history",
                    {}, status="failed")
                session._goal = {
                    "goal_id": "goal-budget-history",
                    "objective": "continue objective",
                    "acceptance": "acceptance",
                    "status": "budget_exceeded",
                    "generation": 1,
                    "run_id": "run-old",
                    "execution": {
                        "budget": {"max_tokens": 10, "max_attempts": 2},
                        "budget_revision": 0,
                        "budget_revision_hash": "",
                        "budget_history": [],
                    },
                }
                with patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as starter:
                    first = session.goal_action({
                        "action": "revise_budget",
                        "budget": {"max_tokens": 20},
                        "message": "continue first",
                        "owner": "tester",
                    })
                    self.assertTrue(first["ok"])
                    first_execution = first["goal"]["execution"]
                    expected_first = hashlib.sha256(json.dumps({
                        "budget": {"max_tokens": 20, "max_attempts": 2},
                        "revision": 1,
                    }, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")).hexdigest()
                    self.assertEqual(first_execution["budget_revision"], 1)
                    self.assertEqual(
                        first_execution["budget_revision_hash"], expected_first)
                    self.assertEqual(first_execution["budget_history"], [{
                        "budget": {"max_tokens": 10, "max_attempts": 2},
                        "run_id": "run-old",
                        "status": "budget_exceeded",
                        "budget_revision_hash": "",
                    }])

                    session.busy = False
                    session._goal["status"] = "budget_exceeded"
                    session._goal["run_id"] = "run-second"
                    second = session.goal_action({
                        "action": "revise_budget",
                        "budget": {"max_tokens": 30},
                    })
                    self.assertTrue(second["ok"])
                    second_execution = second["goal"]["execution"]
                    self.assertEqual(second_execution["budget_revision"], 2)
                    self.assertEqual(second_execution["budget"], {
                        "max_tokens": 30, "max_attempts": 2,
                    })
                    self.assertEqual(
                        second_execution["budget_history"][1]["run_id"],
                        "run-second")
                    self.assertEqual(
                        second_execution["budget_history"][1][
                            "budget_revision_hash"], expected_first)
                    self.assertEqual(starter.call_count, 2)
                    self.assertEqual(starter.call_args_list[0].kwargs,
                                     {"resume": True, "allow_finished": True})
            finally:
                session.close()

    def test_goal_revise_budget_rolls_back_on_persistence_or_resume_failure(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session.store.create_task(
                    session.session_id, "budget-resume-task",
                    f"web-goal-request:{session.session_id}:goal-budget-resume-rollback",
                    {}, status="failed")
                session._goal = {
                    "goal_id": "goal-budget-rollback",
                    "objective": "continue objective",
                    "acceptance": "acceptance",
                    "status": "budget_exceeded",
                    "generation": 1,
                    "run_id": "run-old",
                    "task_id": "budget-resume-task",
                    "execution": {
                        "budget": {"max_tokens": 10},
                        "budget_revision": 0,
                        "budget_revision_hash": "",
                        "budget_history": [],
                    },
                }
                before = deepcopy(session._goal)
                with patch.object(
                        session, "_persist_goal_locked", return_value=False) as persist, \
                        patch.object(
                            session, "_start_durable_goal",
                            return_value=(False, "task ledger blocked")) as start:
                    result = session.goal_action({
                        "action": "revise_budget",
                        "budget": {"max_tokens": 20},
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "budget_revision_persistence_failed")
                start.assert_not_called()
                persist.assert_called_once()
                self.assertEqual(session._goal, before)
            finally:
                session.close()

        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session.store.create_task(
                    session.session_id, "budget-resume-task",
                    f"web-goal-request:{session.session_id}:goal-budget-resume-rollback",
                    {}, status="failed")
                session._goal = {
                    "goal_id": "goal-budget-resume-rollback",
                    "objective": "continue objective",
                    "acceptance": "acceptance",
                    "status": "budget_exceeded",
                    "generation": 1,
                    "run_id": "run-old",
                    "task_id": "budget-resume-task",
                    "execution": {
                        "budget": {"max_tokens": 10},
                        "budget_revision": 0,
                        "budget_revision_hash": "",
                        "budget_history": [],
                    },
                }
                before = deepcopy(session._goal)
                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(False, "task ledger blocked")) as starter:
                    result = session.goal_action({
                        "action": "revise_budget",
                        "budget": {"max_tokens": 20},
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "budget_revision_start_refused")
                self.assertEqual(session._goal, before)
                starter.assert_called_once_with(
                    "continue objective", resume=True, allow_finished=True)
            finally:
                session.close()

    def test_goal_resume_without_budget_override_keeps_existing_budget(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "goal-budget-resume",
                    "objective": "continue objective",
                    "acceptance": "acceptance",
                    "status": "budget_exceeded",
                    "generation": 1,
                    "run_id": "run-old",
                    "execution": {
                        "budget": {"max_tokens": 10, "max_attempts": 2},
                    },
                }
                before_budget = deepcopy(session._goal["execution"]["budget"])
                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(False, "resume blocked")) as starter:
                    result = session.goal_action({
                        "action": "resume", "message": "continue",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "start_refused")
                self.assertEqual(
                    session._goal["execution"]["budget"], before_budget)
                starter.assert_called_once_with("continue", resume=True)
            finally:
                session.close()

    def test_goal_revise_budget_reopens_failed_task_with_new_budget(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(input_tokens=10, output_tokens=10),
                executor=_FakeExecutor())
            try:
                started = session.goal_action({
                    "action": "start", "goal_id": "goal-budget-reopen",
                    "objective": "objective", "acceptance": "acceptance",
                    "budget": {"max_tokens": 1},
                })
                self.assertTrue(started["ok"])
                _wait_idle(session)
                before = session.goal_snapshot()["goal"]
                self.assertEqual(before["status"], "budget_exceeded")
                self.assertEqual(before["task_status"], "failed")
                before_generation = before["task_generation"]

                revised = session.goal_action({
                    "action": "revise_budget",
                    "budget": {"max_tokens": 100},
                })
                self.assertTrue(revised["ok"])
                self.assertTrue(revised["revised"])
                self.assertEqual(revised["budget_revision"], 1)
                _wait_idle(session)
                after = session.goal_snapshot()["goal"]
                self.assertEqual(after["task_generation"], before_generation + 1)
                self.assertNotEqual(after["status"], "budget_exceeded")
                self.assertEqual(
                    session.store.get_task(after["task_id"])["budget"]["max_tokens"],
                    100)
                runs = session.store.list_runs(session.session_id)
                self.assertGreaterEqual(len(runs), 2)
                self.assertNotEqual(runs[-1]["status"], "budget_exceeded")
            finally:
                session.close()

    def test_goal_resume_rejects_changed_advisor_prompt_profile_without_runtime(self):
        profile = self._advisor_profile("deepseek-v4.1-flash-1214")
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor(), prompt_profile=profile)
            try:
                session._goal = {
                    "goal_id": "resume-profile",
                    "objective": "objective", "acceptance": "acceptance",
                    "status": "needs_reconciliation", "phase": "recovery",
                    "generation": 1, "contract_bound": False,
                    "execution": {
                        "model": profile.model_id,
                        "prompt_profile": {
                            **profile.to_dict(), "prompt_version": "tampered",
                        },
                        "budget": {},
                    },
                }
                with patch("harness.tools.web_chat.server.GoalController.run_durable") as run:
                    accepted, error = session._start_durable_goal(
                        "continue", resume=True)
                self.assertFalse(accepted)
                self.assertIn("prompt profile", error)
                run.assert_not_called()
            finally:
                session.close()

    def test_goal_resume_rejects_changed_advisor_model_without_runtime(self):
        profile = self._advisor_profile("deepseek-v4.1-flash-1214")
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor(), prompt_profile=profile)
            try:
                session._goal = {
                    "goal_id": "resume-model",
                    "objective": "objective", "acceptance": "acceptance",
                    "status": "needs_reconciliation", "phase": "recovery",
                    "generation": 1, "contract_bound": False,
                    "execution": {
                        "model": "different-model",
                        "prompt_profile": profile.to_dict(), "budget": {},
                    },
                }
                with patch("harness.tools.web_chat.server.GoalController.run_durable") as run:
                    accepted, error = session._start_durable_goal(
                        "continue", resume=True)
                self.assertFalse(accepted)
                self.assertIn("model", error)
                run.assert_not_called()
            finally:
                session.close()

    def test_goal_resume_keeps_legacy_execution_without_prompt_profile_readable(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                self.assertIsNone(session._validate_resume_execution_identity({
                    "model": "legacy-model", "budget": {},
                }))
            finally:
                session.close()

    def test_web_goal_runtime_usage_over_budget_stops_before_next_beat(self):
        with TemporaryDirectory() as tmp:
            model = _FakeModel(input_tokens=100, output_tokens=100)
            session = ChatSession(Path(tmp), adapter=model,
                                  executor=_FakeExecutor())
            try:
                started = session.goal_action({
                    "action": "start", "objective": "objective",
                    "acceptance": "acceptance",
                    "budget": {"max_tokens": 20, "max_attempts": 3},
                })
                self.assertTrue(started["ok"])
                _wait_idle(session)
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "budget_exceeded")
                self.assertEqual(goal["phase"], "budget")
                self.assertEqual(goal["reason"], "model_tokens")
                self.assertEqual(model.calls, 1)
                task = session.store.task_by_request(
                    session.session_id,
                    f"web-goal-request:{session.session_id}:{goal['goal_id']}")
                self.assertEqual(task["status"], "failed")
                self.assertEqual(task["budget"]["max_tokens"], 20)
            finally:
                session.close()

    def test_goal_start_uses_durable_task_ledger_and_safe_verification_pause(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                started = session.goal_action({
                    "action": "start", "goal_id": "goal-durable",
                    "objective": "objective", "acceptance": "acceptance",
                })
                self.assertTrue(started["ok"])
                _wait_idle(session)
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["reason"], "awaiting_verification")
                self.assertEqual(goal["beat_count"], 1)
                self.assertEqual(goal["task_status"], "running")
                self.assertEqual(goal["task_generation"], 1)
                self.assertTrue(goal["task_id"].startswith("web-goal-task:"))
                self.assertTrue((Path(tmp) / "journal" / "goal-state.json").is_file())
                task = session.store.task_by_request(
                    session.session_id,
                    "web-goal-request:web-chat:goal-durable")
                self.assertIsNotNone(task)
            finally:
                session.close()

    def test_goal_usage_projection_is_mirrored_in_goal_runner_result(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp),
                adapter=_FakeModel(input_tokens=12, output_tokens=7),
                executor=_FakeExecutor(),
            )
            try:
                started = session.goal_action({
                    "action": "start", "goal_id": "goal-usage",
                    "objective": "objective", "acceptance": "acceptance",
                    "budget": {"max_tokens": 100},
                })
                self.assertTrue(started["ok"])
                _wait_idle(session)

                goal = session.goal_snapshot()["goal"]
                usage = goal["execution"]["usage"]
                self.assertEqual(usage["input_tokens"], 12)
                self.assertEqual(usage["output_tokens"], 7)
                self.assertEqual(usage["total_tokens"], 19)
                self.assertEqual(usage["max_tokens"], 100)
                self.assertEqual(usage["remaining_tokens"], 81)
                self.assertTrue(usage["usage_complete"])
                self.assertTrue(math.isfinite(usage["seconds"]))
                event = next(
                    item for item in reversed(session.hub.snapshot())
                    if item["kind"] == "goal_runner_result")
                self.assertEqual(event["result"]["usage"], usage)
                self.assertEqual(event["goal"]["execution"]["usage"], usage)
            finally:
                session.close()

    def test_goal_usage_is_restored_from_sqlite_on_workspace_restart(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            first = ChatSession(
                workspace,
                adapter=_FakeModel(input_tokens=12, output_tokens=7),
                executor=_FakeExecutor(),
            )
            try:
                self.assertTrue(first.goal_action({
                    "action": "start", "goal_id": "goal-usage-restart",
                    "objective": "objective", "acceptance": "acceptance",
                    "budget": {"max_tokens": 100},
                })["ok"])
                _wait_idle(first)
                expected = first.goal_snapshot()["goal"]["execution"]["usage"]
            finally:
                first.close()

            second = ChatSession(
                workspace, adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                restored = second.goal_snapshot()["goal"]["execution"]["usage"]
                self.assertEqual(
                    {key: restored[key] for key in restored if key != "seconds"},
                    {key: expected[key] for key in expected if key != "seconds"},
                )
                self.assertEqual(restored["seconds"], second.last_run["seconds"])
                self.assertTrue(math.isfinite(restored["seconds"]))
            finally:
                second.close()

    def test_goal_usage_projection_handles_missing_budget_and_incomplete_tokens(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                use_journal=False,
            )
            try:
                session.last_run = {
                    "run_id": "ordinary-chat-run", "seconds": 1.0,
                    "input_tokens": 99, "output_tokens": 1,
                    "accounted_model_tokens": 100, "max_model_tokens": 100,
                    "usage_complete": True,
                }
                start_execution = session._goal_execution_snapshot(
                    {"budget": {"max_tokens": 100}})
                self.assertIsNone(start_execution["usage"])

                complete_without_budget = session._goal_usage_projection(
                    {"budget": {}},
                    {
                        "input_tokens": 12, "output_tokens": 7,
                        "accounted_model_tokens": None,
                        "seconds": 0.25, "usage_complete": True,
                    },
                )
                self.assertIsNotNone(complete_without_budget)
                self.assertIsNone(complete_without_budget["max_tokens"])
                self.assertIsNone(complete_without_budget["remaining_tokens"])
                self.assertTrue(complete_without_budget["usage_complete"])

                incomplete = session._goal_usage_projection(
                    {"budget": {"max_tokens": 100}},
                    {
                        "input_tokens": 12, "output_tokens": None,
                        "accounted_model_tokens": None,
                        "seconds": 0.25, "usage_complete": False,
                    },
                )
                self.assertIsNotNone(incomplete)
                self.assertIsNone(incomplete["total_tokens"])
                self.assertIsNone(incomplete["remaining_tokens"])
                self.assertFalse(incomplete["usage_complete"])
            finally:
                session.close()

    def test_goal_usage_json_excludes_prompt_api_key_and_tool_output(self):
        prompt_secret = "PROMPT-SECRET-DO-NOT-PERSIST"
        api_key_secret = "API-KEY-SECRET-DO-NOT-PERSIST"
        tool_secret = "TOOL-RAW-SECRET-DO-NOT-PERSIST"
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            session = ChatSession(
                workspace,
                adapter=_FakeModel(input_tokens=12, output_tokens=7),
                executor=_FakeExecutor(),
            )
            try:
                session.adapter.api_key = api_key_secret
                self.assertTrue(session.goal_action({
                    "action": "start", "goal_id": "goal-usage-secret",
                    "objective": "objective", "acceptance": "acceptance",
                    "prompt": prompt_secret,
                    "budget": {"max_tokens": 100},
                })["ok"])
                _wait_idle(session)
                with session.lock:
                    session.messages.append({"role": "tool", "content": tool_secret})
                    session.last_run["tool_output"] = tool_secret
                session._publish_goal_state()
                goal_json = (workspace / "journal" / "goal.json").read_text(
                    encoding="utf-8")
                self.assertNotIn(prompt_secret, goal_json)
                self.assertNotIn(api_key_secret, goal_json)
                self.assertNotIn(tool_secret, goal_json)
            finally:
                session.close()

    def test_goal_verifier_is_required_for_completed_status(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier=lambda result: {
                    "verified": True, "evidence_refs": ["host:response:1"],
                })
            try:
                self.assertTrue(session.goal_action({
                    "action": "start", "objective": "objective",
                    "acceptance": "acceptance",
                })["ok"])
                _wait_idle(session)
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "completed")
                self.assertEqual(goal["evidence_refs"], ["host:response:1"])
                self.assertFalse(goal["can_resume"])
            finally:
                session.close()

    def test_cancelled_goal_is_terminal_and_resume_is_rejected(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(delay=0.2),
                executor=_FakeExecutor())
            try:
                self.assertTrue(session.goal_action({
                    "action": "start", "goal_id": "cancelled-goal",
                    "objective": "objective", "acceptance": "acceptance",
                })["ok"])
                stop = session.goal_action({"action": "stop"})
                self.assertTrue(stop["ok"])
                _wait_idle(session)
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "cancelled")
                self.assertFalse(goal["can_resume"])

                resumed = session.goal_action({"action": "resume"})
                self.assertFalse(resumed["ok"])
                self.assertEqual(resumed["error_code"], "invalid_goal_state")
            finally:
                session.close()

    def test_goal_start_reports_a_busy_durable_lease_without_running_adapter(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            lease_key = "goal:web-chat:goal-lease"
            self.assertTrue(session.store.try_acquire_run_lease(lease_key))
            try:
                started = session.goal_action({
                    "action": "start", "goal_id": "goal-lease",
                    "objective": "objective", "acceptance": "acceptance",
                })
                self.assertTrue(started["ok"])
                _wait_idle(session)
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["reason"], "goal_lease_busy")
                self.assertIsNone(session.store.task_by_request(
                    session.session_id,
                    "web-goal-request:web-chat:goal-lease"))
            finally:
                session.store.release_run_lease(lease_key)
                session.close()

    def test_goal_recover_reenters_durable_runner_after_new_session(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            first = ChatSession(workspace, adapter=_FakeModel(),
                                executor=_FakeExecutor())
            try:
                started = first.goal_action({
                    "action": "start", "goal_id": "goal-recover",
                    "objective": "objective", "acceptance": "acceptance",
                })
                self.assertTrue(started["ok"])
                _wait_idle(first)
                task = first.store.task_by_request(
                    first.session_id,
                    "web-goal-request:web-chat:goal-recover")
                self.assertEqual(task["generation"], 1)
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_FakeModel(),
                                 executor=_FakeExecutor())
            try:
                recovered = second.goal_action({
                    "action": "recover", "owner": "recovery-test",
                })
                self.assertTrue(recovered["ok"])
                _wait_idle(second)
                task = second.store.task_by_request(
                    second.session_id,
                    "web-goal-request:web-chat:goal-recover")
                self.assertEqual(task["generation"], 2)
                self.assertEqual(second.goal_snapshot()["goal"]["status"], "paused")
            finally:
                second.close()

    def test_goal_recover_continues_when_recovery_event_publish_fails(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "recover-event-failure",
                    "objective": "recover safely",
                    "acceptance": "recovery must run",
                    "status": "paused", "phase": "paused",
                    "next_action": "recover", "generation": 1,
                    "can_resume": True, "reason": "",
                }
                original_publish = session.hub.publish

                def publish(kind, **kwargs):
                    if kind == "goal_recovery":
                        raise RuntimeError("event hub unavailable")
                    return original_publish(kind, **kwargs)

                with patch.object(session.hub, "publish",
                                  side_effect=publish), \
                     patch.object(session, "recover_session",
                                  return_value={
                                      "ok": False,
                                      "error": "nothing to recover",
                                      "recovery": {"can_recover": False},
                                  }) as recover, \
                     patch.object(session, "_start_durable_goal",
                                  return_value=(False, "resume refused")):
                    result = session.goal_action({
                        "action": "recover", "owner": "event-test",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "start_refused")
                self.assertTrue(result["event_publish_failed"])
                self.assertNotEqual(result["goal"]["status"], "recovering")
                self.assertTrue(
                    result["goal"]["execution"]["event_publish_failed"])
                self.assertEqual(
                    result["goal"]["execution"]["event_kind"],
                    "goal_recovery")
                recover.assert_called_once_with()
            finally:
                session.close()

    def test_goal_recover_repairs_completed_sqlite_snapshot_without_new_generation(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("task-completed-snapshot", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                task_id = bundle.engineer_envelope.task_id
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="queued")
                grade = BinaryGrade.from_envelope(
                    bundle.engineer_envelope,
                    (BinaryScore("exists", 1, ("tool_success",)),),
                    "automated_check",
                )
                state = GoalState(
                    status="completed", goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="done", beat_count=1, checkpoint_ref="cp-1",
                    evidence_refs=("tool_success",), reason="verified",
                    revision=3, intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash,
                    task_id=task_id, task_generation=1, last_grade=grade,
                )
                self.assertTrue(session.store.commit_task_turn_with_goal_snapshot(
                    task_id, 1, "completed", "cp-1", state.to_dict()))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile", "can_resume": False,
                    "reason": "task_binding_mismatch",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": "", "task_status": "", "task_generation": None,
                    "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                }
                with patch.object(session, "recover_session",
                                  side_effect=AssertionError("session recovery")), \
                        patch.object(session, "_start_durable_goal",
                                     side_effect=AssertionError("new Goal run")):
                    result = session.goal_action({
                        "action": "recover", "owner": "snapshot-test",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["reconciled"])
                self.assertEqual(result["goal"]["status"], "completed")
                self.assertEqual(result["goal"]["generation"], 1)
                self.assertEqual(result["goal"]["task_status"], "completed")
                self.assertEqual(result["goal"]["task_id"], task_id)
                self.assertEqual(session.adapter.calls, 0)
            finally:
                session.close()

    def test_goal_reconcile_explicitly_rearms_pending_task_without_starting_model(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("manual-goal-reconcile", self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                task_id = bundle.engineer_envelope.task_id
                checkpoint = "cp-reconcile"
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="needs_reconciliation",
                    checkpoint_ref=checkpoint)
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile",
                    reason="runtime_start_intent",
                    intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash,
                    handoff_id=bundle.handoff_id,
                    task_id=task_id, task_generation=1,
                    pending_task_start={
                        "task_id": task_id, "generation": 1,
                        "checkpoint_ref": checkpoint,
                        "reason": "runtime_start_intent",
                    },
                )
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile", "can_resume": False,
                    "reason": "runtime_start_intent",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "needs_reconciliation",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                }
                with patch.object(session, "_start_durable_goal",
                                  side_effect=AssertionError("model must not start")):
                    result = session.goal_action({
                        "action": "continue_after_reconciliation",
                        "confirmed": True, "evidence": "operator confirmed read-only result",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["ready_for_recovery"])
                self.assertEqual(result["goal"]["status"], "paused")
                self.assertEqual(result["goal"]["next_action"], "recover")
                task = session.store.get_task(task_id)
                self.assertEqual(task["status"], "queued")
                restored = GoalState.from_dict(json.loads(
                    (session.journal_dir / "goal-state.json").read_text(encoding="utf-8")))
                self.assertIsNone(restored.pending_task_start)
                self.assertTrue(any(
                    item.startswith("manual_reconciliation:")
                    for item in restored.evidence_refs))
            finally:
                session.close()

    def test_goal_reconcile_accepts_queued_task_after_tool_reconcile(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("manual-goal-reconcile", self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                task_id = bundle.engineer_envelope.task_id
                checkpoint = "cp-reconcile"
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="queued",
                    checkpoint_ref=checkpoint)
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile",
                    reason="runtime_start_intent",
                    intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash,
                    handoff_id=bundle.handoff_id,
                    task_id=task_id, task_generation=1,
                    pending_task_start={
                        "task_id": task_id, "generation": 1,
                        "checkpoint_ref": checkpoint,
                        "reason": "runtime_start_intent",
                    },
                )
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile", "can_resume": False,
                    "reason": "runtime_start_intent",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "queued",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                }
                with patch.object(session, "_start_durable_goal",
                                  side_effect=AssertionError("model must not start")):
                    result = session.goal_action({
                        "action": "continue_after_reconciliation",
                        "confirmed": True, "evidence": "operator confirmed read-only result",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["ready_for_recovery"])
                self.assertEqual(result["goal"]["status"], "paused")
                self.assertEqual(result["goal"]["next_action"], "recover")
                task = session.store.get_task(task_id)
                self.assertEqual(task["status"], "queued")
                restored = GoalState.from_dict(json.loads(
                    (session.journal_dir / "goal-state.json").read_text(encoding="utf-8")))
                self.assertIsNone(restored.pending_task_start)
                self.assertTrue(any(
                    item.startswith("manual_reconciliation:")
                    for item in restored.evidence_refs))
            finally:
                session.close()

    def test_goal_recover_requires_budget_confirmation_for_queued_task(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "goal-budget-recovery",
                    "objective": "resume safely", "acceptance": "budget is known",
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile", "generation": 2,
                    "can_resume": False, "reason": "budget_snapshot_missing",
                    "task_id": "task-budget-recovery", "task_status": "queued",
                    "task_generation": 1, "contract_bound": False,
                }
                with patch.object(session, "_engineer_batches_projection",
                                  return_value=[]), \
                     patch.object(session, "recover_session",
                                  side_effect=AssertionError("budget gate must not start model")) as recover, \
                     patch.object(session, "_start_durable_goal",
                                  side_effect=AssertionError("budget gate must not start Goal")) as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "budget-recovery-test",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"],
                                 "budget_confirmation_required")
                self.assertEqual(result["goal"]["reason"],
                                 "budget_snapshot_missing")
                recover.assert_not_called()
                start.assert_not_called()
            finally:
                session.close()

    def test_goal_reconcile_budget_confirmation_starts_fresh_generation(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("manual-budget-reconfirm", self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                task_id = bundle.engineer_envelope.task_id
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="needs_reconciliation")
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile",
                    reason="budget_snapshot_missing",
                    intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash,
                    handoff_id=bundle.handoff_id,
                    task_id=task_id, task_generation=1,
                    pending_task_start={
                        "task_id": task_id, "generation": 1,
                        "checkpoint_ref": "", "reason": "runtime_start_intent",
                    },
                )
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile", "can_resume": False,
                    "reason": "budget_snapshot_missing",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "needs_reconciliation",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                    "execution": {"budget": {"max_tokens": 1000}},
                }
                with patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as start:
                    result = session.goal_action({
                        "action": "continue_after_reconciliation",
                        "confirmed": True,
                        "budget_confirmed": True,
                        "evidence": "operator confirmed read-only result",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["budget_reconfirmed"])
                self.assertEqual(result["goal"]["status"], "running")
                start.assert_called_once_with(bundle.intent_slice.objective,
                                              resume=False)
            finally:
                session.close()

    def test_goal_reconcile_requires_confirmation_and_evidence(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("manual-goal-reconcile-validation",
                                  self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1,
                    "contract_bound": True,
                    "status": "needs_reconciliation",
                }
                missing = session.goal_action({
                    "action": "continue_after_reconciliation", "confirmed": True,
                })
                self.assertFalse(missing["ok"])
                self.assertEqual(missing["error_code"],
                                 "reconciliation_evidence_required")
                unconfirmed = session.goal_action({
                    "action": "continue_after_reconciliation",
                    "evidence": "operator confirmed read-only result",
                })
                self.assertFalse(unconfirmed["ok"])
                self.assertEqual(unconfirmed["error_code"],
                                 "reconciliation_confirmation_required")
            finally:
                session.close()

    def test_new_session_reconciles_stale_web_goal_projection_from_durable_state(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            first = ChatSession(workspace, adapter=_FakeModel(),
                                executor=_FakeExecutor())
            try:
                self.assertTrue(first.goal_action({
                    "action": "start", "goal_id": "goal-projection",
                    "objective": "objective", "acceptance": "acceptance",
                })["ok"])
                _wait_idle(first)
            finally:
                first.close()
            goal_path = workspace / "journal" / "goal.json"
            payload = json.loads(goal_path.read_text(encoding="utf-8"))
            payload["goal"].update({
                "beat_count": 0, "checkpoint_ref": "", "task_id": "",
                "task_status": "", "task_generation": None,
            })
            goal_path.write_text(json.dumps(payload), encoding="utf-8")

            second = ChatSession(workspace, adapter=_FakeModel(),
                                 executor=_FakeExecutor())
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["beat_count"], 1)
                self.assertEqual(goal["task_generation"], 1)
                self.assertEqual(goal["task_status"], "running")
                self.assertTrue(goal["task_id"].startswith("web-goal-task:"))
            finally:
                second.close()

    def test_reconcile_repairs_projection_behind_durable_task_generation(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                task_id = "task-generation-projection"
                request_id = f"web-goal-request:{session.session_id}:goal-generation-projection"
                session.store.create_task(
                    session.session_id, task_id, request_id, {},
                    status="completed", checkpoint_ref="cp-generation")
                session.store.renew_task_generation(task_id, allow_finished=True)
                durable = GoalState(
                    status="completed", goal_id="goal-generation-projection",
                    objective="objective", acceptance="acceptance", phase="done",
                    task_id=task_id, task_generation=2,
                    checkpoint_ref="cp-generation", reason="verified")
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(durable.to_dict()), encoding="utf-8")
                session._goal = {
                    "goal_id": durable.goal_id, "objective": durable.objective,
                    "acceptance": durable.acceptance, "status": "completed",
                    "phase": "done", "next_action": "", "reason": "verified",
                    "can_resume": False, "beat_count": 1, "generation": 1,
                    "checkpoint_ref": "cp-generation", "evidence_refs": [],
                    "owner": "model", "run_id": "", "task_id": task_id,
                    "task_status": "completed", "task_generation": 1,
                    "contract_bound": False, "intent_hash": "",
                    "envelope_hash": "", "handoff_id": "", "last_grade": None,
                }
                session._persist_goal_locked()

                session._reconcile_goal_projection()

                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "completed")
                self.assertEqual(goal["task_generation"], 2)
                self.assertEqual(goal["reason"], "verified")
            finally:
                session.close()

    def test_goal_actions_and_regular_chat_are_observable_over_http(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel("pong"),
                                  executor=_FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, started = _post(base, "/api/goal", {
                    "action": "start", "objective": "solve task",
                    "acceptance": "flag is captured",
                })
                self.assertEqual(status, 202)
                self.assertTrue(started["ok"])
                _wait_idle(session)

                checkpoint = session.goal_action({
                    "action": "checkpoint", "checkpoint_ref": "cp-1",
                    "evidence_refs": ["log:1", "result:2"],
                })
                self.assertTrue(checkpoint["ok"])
                self.assertEqual(checkpoint["goal"]["checkpoint_ref"], "cp-1")

                takeover = session.goal_action({"action": "takeover", "owner": "reviewer"})
                self.assertTrue(takeover["ok"])
                resumed = session.goal_action({"action": "resume", "message": "continue"})
                self.assertTrue(resumed["ok"])
                _wait_idle(session)
                stopped = session.goal_action({"action": "stop"})
                self.assertFalse(stopped["ok"])
                self.assertEqual(stopped["error"], "no active run")

                goal = json.loads(urllib.request.urlopen(base + "/api/goal", timeout=5).read())
                self.assertEqual(goal["goal"]["objective"], "solve task")
                self.assertGreaterEqual(goal["goal"]["generation"], 3)
                self.assertIn(goal["goal"]["status"], {"completed", "stopped"})

                chat_status, chat = _post(base, "/api/chat", {"message": "ordinary"})
                self.assertEqual(chat_status, 202)
                self.assertTrue(chat["accepted"])
                _wait_idle(session)
                self.assertEqual(session.messages[-1]["content"], "pong")
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_goal_plan_approval_survives_approval_event_publish_failure(self):
        with TemporaryDirectory() as tmp:
            advisor = _AdvisorFakeModel()
            engineer = get_builtin_prompt_profile(
                "model_prompt.astra.authorization_first")
            session = ChatSession(
                Path(tmp), adapter=advisor, executor=_FakeExecutor(),
                prompt_profile=get_builtin_prompt_profile(
                    "model_prompt.deepseek.structured"),
                engineer_prompt_profile=engineer, defer_catalog=True,
            )
            try:
                proposed = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "读取授权文件", "acceptance": "返回文件内容",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "engineer_prompt_profile": engineer.to_dict(),
                })
                self.assertTrue(proposed["ok"])
                original_publish = session.hub.publish

                def publish(kind, **kwargs):
                    if kind == "goal_plan_approved":
                        raise RuntimeError("event hub unavailable")
                    return original_publish(kind, **kwargs)

                with patch.object(session.hub, "publish",
                                  side_effect=publish):
                    approved = session.goal_action({
                        "action": "approve_plan", **proposed["proposal"],
                    })
                self.assertTrue(approved["ok"])
                self.assertTrue(approved["event_publish_failed"])
                self.assertEqual(approved["approval_status"], "approved")
                self.assertEqual(session._goal_proposal["status"], "approved")
                persisted = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(persisted["proposal"]["status"], "approved")
            finally:
                session.close()

    def test_goal_resume_continues_when_resume_event_publish_fails(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "resume-event-failure",
                    "objective": "resume safely",
                    "acceptance": "resume refusal is recorded",
                    "status": "paused", "phase": "paused",
                    "next_action": "resume", "generation": 1,
                    "can_resume": True, "reason": "",
                }
                original_publish = session.hub.publish

                def publish(kind, **kwargs):
                    if kind == "model_resume":
                        raise RuntimeError("event hub unavailable")
                    return original_publish(kind, **kwargs)

                with patch.object(session.hub, "publish",
                                  side_effect=publish), \
                     patch.object(session, "_start_durable_goal",
                                  return_value=(False, "resume refused")) as start:
                    result = session.goal_action({
                        "action": "resume", "message": "continue",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "start_refused")
                self.assertTrue(result["event_publish_failed"])
                self.assertEqual(result["goal"]["status"], "paused")
                self.assertEqual(result["goal"]["next_action"], "resume")
                self.assertTrue(
                    result["goal"]["execution"]["event_publish_failed"])
                self.assertEqual(
                    result["goal"]["execution"]["event_kind"],
                    "model_resume")
                start.assert_called_once()
            finally:
                session.close()

    def test_goal_plan_keeps_persisted_proposal_when_plan_event_publish_fails(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_AdvisorFakeModel(), executor=_FakeExecutor(),
                prompt_profile=get_builtin_prompt_profile(
                    "model_prompt.deepseek.structured"),
                engineer_prompt_profile=get_builtin_prompt_profile(
                    "model_prompt.astra.authorization_first"),
                defer_catalog=True,
            )
            try:
                original_publish = session.hub.publish

                def publish(kind, **kwargs):
                    if kind == "goal_plan_proposed":
                        raise RuntimeError("event hub unavailable")
                    return original_publish(kind, **kwargs)

                with patch.object(session.hub, "publish",
                                  side_effect=publish):
                    result = session.goal_action({
                        "action": "plan", "goal_id": "goal-plan",
                        "parent_intent_hash": "a" * 64, "generation": 1,
                        "objective": "读取授权文件", "acceptance": "返回文件内容",
                        "authorized_tools": ["read_file"],
                        "authorized_paths": ["workspace/a.txt"],
                        "prohibitions": ["不得读取其他路径"],
                        "report_schema": "oi.engineer.report.v1",
                        "engineer_prompt_profile": get_builtin_prompt_profile(
                            "model_prompt.astra.authorization_first").to_dict(),
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["event_publish_failed"])
                self.assertEqual(session._goal_proposal["status"], "pending")
                persisted = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(persisted["proposal"]["status"], "pending")
            finally:
                session.close()

    def test_goal_runner_result_event_failure_keeps_terminal_goal_state(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "runner-event-failure",
                    "objective": "finish safely",
                    "acceptance": "terminal state is retained",
                    "status": "running", "phase": "model_run",
                    "next_action": "model_run", "generation": 1,
                    "can_resume": False, "reason": "",
                    "execution": {},
                }
                with session.lock:
                    self.assertTrue(session._persist_goal_locked())
                original_publish = session.hub.publish

                def publish(kind, **kwargs):
                    if kind == "goal_runner_result":
                        raise RuntimeError("event hub unavailable")
                    return original_publish(kind, **kwargs)

                with patch.object(session.hub, "publish",
                                  side_effect=publish):
                    session._goal_runner_finished({
                        "status": "completed", "reason": "verified",
                        "phase": "done", "next_action": "",
                        "classification": "", "route_action": "",
                        "task_id": "", "task_status": "completed",
                        "generation": 1, "evidence_refs": ["tool_success"],
                    })
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "completed")
                self.assertEqual(goal["phase"], "done")
                self.assertTrue(goal["execution"]["event_publish_failed"])
                self.assertEqual(goal["execution"]["event_kind"],
                                 "goal_runner_result")
                persisted = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                persisted_goal = persisted["goal"]
                self.assertEqual(persisted_goal["status"], "completed")
                self.assertEqual(persisted_goal["phase"], "done")
                self.assertTrue(persisted_goal["execution"]["event_publish_failed"])
                self.assertEqual(persisted_goal["execution"]["event_kind"],
                                 "goal_runner_result")
            finally:
                session.close()

    def test_goal_checkpoint_persists_when_checkpoint_event_publish_fails(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "checkpoint-event-failure",
                    "objective": "record checkpoint",
                    "acceptance": "checkpoint is durable",
                    "status": "paused", "phase": "paused",
                    "next_action": "resume", "generation": 1,
                    "can_resume": True, "reason": "",
                    "evidence_refs": [],
                }
                original_publish = session.hub.publish

                def publish(kind, **kwargs):
                    if kind == "goal_checkpoint":
                        raise RuntimeError("event hub unavailable")
                    return original_publish(kind, **kwargs)

                with patch.object(session.hub, "publish",
                                  side_effect=publish):
                    result = session.goal_action({
                        "action": "checkpoint", "checkpoint_ref": "cp-failure",
                        "evidence_refs": ["evidence:1"],
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["event_publish_failed"])
                self.assertEqual(result["goal"]["checkpoint_ref"], "cp-failure")
                self.assertEqual(result["goal"]["phase"], "checkpointed")
                self.assertTrue(
                    result["goal"]["execution"]["event_publish_failed"])
                persisted = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(
                    persisted["goal"]["checkpoint_ref"], "cp-failure")
            finally:
                session.close()

    def test_missing_svip_goal_http_rejects_and_goal_sse_exposes_block(self):
        credentials = ("legacy-llm-secret", "legacy-web-secret")
        with TemporaryDirectory() as tmp, patch.dict(
                os.environ,
                {"LLM_API_KEY": credentials[0],
                 "OI_WEB_API_KEY": credentials[1]},
                clear=True):
            session = ChatSession(
                Path(tmp), adapter=None, use_journal=True, defer_catalog=True)
            original_wait = session.hub.wait

            def bounded_wait(cursor, timeout=15.0):
                return original_wait(cursor, min(float(timeout), 0.1))

            session.hub.wait = bounded_wait
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(
                target=server.serve_forever,
                name="web-goal-svip-http-server",
                daemon=True,
            )
            thread.start()
            response = None
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                cursor = session.hub.cursor()
                status, rejected = _post(base, "/api/goal", {
                    "action": "start",
                    "objective": "solve task",
                    "acceptance": "flag is captured",
                })
                self.assertEqual(status, 400)
                self.assertFalse(rejected["ok"])
                self.assertEqual(
                    rejected["error_code"], "svip_configuration_required")
                self.assertIsNone(session.goal_snapshot()["goal"])

                try:
                    response = urllib.request.urlopen(
                        base + "/api/goal/events?cursor="
                        + urllib.parse.quote(cursor),
                        timeout=5,
                    )
                except urllib.error.HTTPError as exc:
                    exc.close()
                    raise
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(),
                                 "text/event-stream")
                event = _read_sse_event(response)
                self.assertEqual(event["kind"], "goal_start_blocked")
                self.assertEqual(event["classification"], "CAPABILITY_GAP")
                self.assertEqual(
                    event["error_code"], "svip_configuration_required")
                self.assertEqual(event["session_id"], session.session_id)

                goal_events = [
                    item for item in session.hub.snapshot()
                    if item.get("kind") in GOAL_EVENT_KINDS
                ]
                self.assertEqual(goal_events, [event])

                public_event = json.dumps(event, ensure_ascii=False)
                self.assertNotIn(session.adapter.base_url, public_event)
                self.assertNotIn(session.adapter.model, public_event)
                for credential in credentials:
                    self.assertNotIn(credential, public_event)
            finally:
                try:
                    if response is not None:
                        response.close()
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())
                finally:
                    session.close()

    def test_goal_sse_filters_events_and_emits_classifications_and_terminal_state(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                self.assertTrue(session.goal_action({
                    "action": "start", "objective": "objective",
                    "acceptance": "acceptance",
                })["ok"])
                _wait_idle(session)
                session.active_run_id = "run-classification"
                for error_kind in (
                        "MODEL_REFUSAL", "PROVIDER_CONTENT_FILTER", "INCOMPLETE_REASONING"):
                    session._on_response(ModelResponse(
                        text="", blocked=True, error_kind=error_kind,
                        finish_reason=error_kind.lower()))
                expected = [event for event in session.hub.snapshot()
                            if event["kind"] in {
                                "goal_state", "model_refusal", "provider_content_filter",
                                "incomplete_reasoning", "model_error", "goal_checkpoint",
                                "model_takeover", "model_resume", "goal_recovery",
                                "goal_runner_result", "goal_plan_proposed",
                            }]
                response = urllib.request.urlopen(
                    base + "/api/goal/events?cursor="
                    + urllib.parse.quote(session.hub.event_id(0)), timeout=5)
                try:
                    events = [_read_sse_event(response) for _ in range(len(expected) + 1)]
                finally:
                    response.close()
                kinds = [event["kind"] for event in events]
                self.assertIn("goal_state", kinds)
                self.assertIn("model_refusal", kinds)
                self.assertIn("provider_content_filter", kinds)
                self.assertIn("incomplete_reasoning", kinds)
                self.assertTrue(all(kind in {
                    "goal_state", "goal_checkpoint", "model_takeover", "model_resume",
                    "goal_recovery", "model_refusal", "provider_content_filter",
                    "incomplete_reasoning", "model_error", "event_gap",
                    "goal_runner_result", "goal_plan_proposed",
                } for kind in kinds))
                terminal = next(event for event in reversed(events)
                                if event["kind"] == "goal_state")
                self.assertEqual(terminal["goal"]["status"], "paused")
                self.assertTrue(terminal["goal"]["can_resume"])
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_goal_route_rejects_missing_fields_and_busy_start(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(delay=0.2),
                                  executor=_FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, payload = _post(base, "/api/goal", {"action": "start"})
                self.assertEqual(status, 400)
                self.assertEqual(payload["error_code"], "missing_fields")
                session.start_run("ordinary")
                status, payload = _post(base, "/api/goal", {
                    "action": "start", "objective": "new",
                    "acceptance": "done",
                })
                self.assertEqual(status, 409)
                self.assertEqual(payload["error_code"], "busy")
                _wait_idle(session)
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_goal_plan_returns_needs_review_without_starting_engineer(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            profile = self._advisor_profile(adapter.model)
            engineer_profile = self._engineer_profile()
            session = ChatSession(Path(tmp), adapter=adapter,
                                  executor=_FakeExecutor(),
                                  prompt_profile=profile,
                                  engineer_prompt_profile=engineer_profile)
            try:
                result = session.goal_action({
                    "action": "plan",
                    "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64,
                    "generation": 1,
                    "objective": "拆分一个授权文件闭环",
                    "acceptance": "得到受限工程师计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "needs_review")
                self.assertTrue(result["review_required"])
                self.assertFalse(result["execution_started"])
                self.assertEqual(result["plan"]["classification"], "accepted")
                self.assertEqual(
                    session._goal_proposal["bundles"][0]["engineer_envelope"]
                    ["prompt_profile"]["prompt_id"], engineer_profile.prompt_id)
                self.assertEqual(session._goal_proposal["handoff_id"], "")
                self.assertIsNone(
                    session._goal_proposal["bundles"][0]["context_handoff"])
                template = get_builtin_prompt_profile_registry().resolve(profile)
                self.assertTrue(adapter.last_messages[0]["content"].startswith(
                    template + "\n"))
                self.assertEqual(adapter.last_context.allow_tool_calls, False)
                self.assertIsNone(adapter.last_context.response_format)
                self.assertFalse(session.busy)
                self.assertIsNone(session.goal_snapshot()["goal"])
            finally:
                session.close()

    def test_goal_replan_approval_requires_explicit_atomic_resume(self):
        with TemporaryDirectory() as tmp:
            session, parent_bundle, proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            try:
                parent_task_id = parent_bundle.engineer_envelope.task_id
                parent_task_before = session.store.get_task(parent_task_id)
                parent_snapshot_before = session.store.get_goal_snapshot(
                    parent_task_id)
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 1)

                start_blocked = session.goal_action({
                    "action": "start",
                    "proposal_id": proposal["proposal_id"],
                })
                self.assertFalse(start_blocked["ok"])
                self.assertEqual(
                    start_blocked["error_code"], "replan_resume_required")
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 1)

                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")) as starter:
                    resumed = session.goal_action({
                        "action": "resume", "message": "continue",
                    })

                self.assertTrue(resumed["ok"])
                self.assertTrue(resumed["adopted"])
                self.assertFalse(resumed["replan_reconciled"])
                starter.assert_called_once_with(
                    "continue", resume=False, adopted=True)
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 2)
                self.assertEqual(
                    session.store.get_task(parent_task_id),
                    parent_task_before,
                )
                self.assertEqual(
                    session.store.get_goal_snapshot(parent_task_id),
                    parent_snapshot_before,
                )

                new_task_id = proposal["task_id"]
                task = session.store.get_task(new_task_id)
                self.assertEqual(task["generation"], 1)
                self.assertEqual(task["status"], "queued")
                self.assertEqual(task["budget"], parent_task_before["budget"])
                self.assertEqual(task["deadline"], parent_task_before["deadline"])
                self.assertEqual(
                    task["request_id"],
                    WebGoalTaskAdapter.request_id_for(
                        session.session_id, "goal-web", 2, new_task_id),
                )

                snapshot = session.store.get_goal_snapshot(new_task_id)
                self.assertEqual(snapshot["generation"], 1)
                self.assertEqual(
                    snapshot["revision"],
                    parent_snapshot_before["revision"] + 1,
                )
                state = snapshot["state"]
                selected = session.goal_contract_bundle
                self.assertEqual(state["goal_id"], "goal-web")
                self.assertEqual(state["objective"], selected.intent_slice.objective)
                self.assertEqual(state["acceptance"], selected.intent_slice.acceptance)
                self.assertEqual(state["intent_hash"], selected.intent_hash)
                self.assertEqual(state["envelope_hash"], selected.envelope_hash)
                self.assertEqual(state["handoff_id"], selected.handoff_id)
                self.assertEqual(state["task_id"], new_task_id)
                self.assertEqual(state["task_generation"], 1)
                self.assertEqual(
                    state["evidence_refs"],
                    parent_snapshot_before["state"]["evidence_refs"] + [
                        session._replan_migration_marker(
                            session._goal_proposal),
                    ],
                )
                self.assertEqual(state["stagnation_count"], 0)
                self.assertEqual(state["failure_count"], 0)
                self.assertEqual(state["reason"], "")
                self.assertEqual(state["failure_classification"], "")
                self.assertIsNone(state["last_grade"])
                self.assertEqual(
                    json.loads((session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8")),
                    state,
                )
                self.assertEqual(session._goal["generation"], 2)
                self.assertEqual(session._goal["task_id"], new_task_id)
            finally:
                session.close()

    def test_goal_replan_resume_recovers_task_without_initial_snapshot(self):
        with TemporaryDirectory() as tmp:
            session, parent_bundle, proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            try:
                parent_task = session.store.get_task(
                    parent_bundle.engineer_envelope.task_id)
                request_id = WebGoalTaskAdapter.request_id_for(
                    session.session_id, "goal-web", 2, proposal["task_id"])
                session.store.create_task(
                    session.session_id, proposal["task_id"], request_id,
                    dict(parent_task["budget"]), deadline=parent_task["deadline"],
                    status="queued",
                )
                self.assertIsNone(
                    session.store.get_goal_snapshot(proposal["task_id"]))

                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")) as starter:
                    resumed = session.goal_action({
                        "action": "resume", "message": "continue",
                    })

                self.assertTrue(resumed["ok"])
                starter.assert_called_once_with(
                    "continue", resume=False, adopted=True)
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 2)
                snapshot = session.store.get_goal_snapshot(proposal["task_id"])
                self.assertIsNotNone(snapshot)
                self.assertIn(
                    session._replan_migration_marker(session._goal_proposal),
                    snapshot["state"]["evidence_refs"],
                )
            finally:
                session.close()

    def test_failed_tool_goal_can_resume_only_through_approved_replan(self):
        with TemporaryDirectory() as tmp:
            session, _parent_bundle, _proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            try:
                with session.lock:
                    session._goal.update(
                        status="failed", phase="error",
                        next_action="recover", can_resume=True,
                        failure_classification="TOOL_FAILURE")
                    self.assertTrue(session._persist_goal_locked())
                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")) as starter:
                    resumed = session.goal_action({
                        "action": "resume", "message": "recover",
                    })
                self.assertTrue(resumed["ok"])
                self.assertTrue(resumed["adopted"])
                starter.assert_called_once_with(
                    "recover", resume=False, adopted=True)
            finally:
                session.close()

    def test_goal_replan_resume_is_idempotent_repairs_projection_and_stops_terminal(self):
        with TemporaryDirectory() as tmp:
            session, _parent_bundle, proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            try:
                new_task_id = proposal["task_id"]
                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")):
                    first = session.goal_action({
                        "action": "resume", "message": "continue",
                    })
                self.assertTrue(first["ok"])

                snapshot = session.store.get_goal_snapshot(new_task_id)
                state = GoalState.from_dict(snapshot["state"])
                renewed = session.store.renew_task_generation(
                    new_task_id, status="running")
                state.task_generation = renewed["generation"]
                state.status = "paused"
                state.phase = "verification"
                state.next_action = "review_or_retry"
                state.beat_count += 1
                state.revision += 1
                self.assertTrue(
                    session.store.commit_task_turn_with_goal_snapshot(
                        new_task_id, renewed["generation"], "running",
                        "cp-adopted", state.to_dict())
                )
                (session.journal_dir / "goal-state.json").write_text(
                    "{broken", encoding="utf-8")

                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")) as starter:
                    second = session.goal_action({
                        "action": "resume", "message": "continue",
                    })

                self.assertTrue(second["ok"])
                self.assertFalse(second["adopted"])
                self.assertTrue(second["replan_reconciled"])
                starter.assert_called_once_with(
                    "continue", resume=True, adopted=False)
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 2)
                self.assertEqual(session._goal["generation"], 2)
                repaired = session.store.get_goal_snapshot(new_task_id)
                self.assertEqual(
                    sum(str(item).startswith("replan_adopted:")
                        for item in repaired["state"]["evidence_refs"]),
                    1,
                )
                self.assertEqual(
                    json.loads((session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8")),
                    repaired["state"],
                )

                terminal_state = GoalState.from_dict(repaired["state"])
                terminal_state.status = "completed"
                terminal_state.phase = "done"
                terminal_state.next_action = ""
                terminal_state.revision += 1
                self.assertTrue(
                    session.store.commit_task_turn_with_goal_snapshot(
                        new_task_id, renewed["generation"], "completed",
                        "cp-done", terminal_state.to_dict())
                )
                with patch.object(
                        session, "_start_durable_goal",
                        side_effect=AssertionError("terminal replan restarted")) as starter:
                    terminal = session.goal_action({
                        "action": "resume", "message": "continue",
                    })
                self.assertTrue(terminal["ok"])
                self.assertFalse(terminal["resumed"])
                self.assertTrue(terminal["reconciled"])
                self.assertEqual(
                    terminal["recovery"]["kind"], "replan_terminal")
                self.assertEqual(terminal["recovery"]["status"], "completed")
                self.assertFalse(starter.called)
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 2)
            finally:
                session.close()

    def test_goal_replan_resume_survives_session_restart(self):
        with TemporaryDirectory() as tmp:
            session, parent_bundle, proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            parent_task_id = parent_bundle.engineer_envelope.task_id
            parent_task = session.store.get_task(parent_task_id)
            parent_snapshot = session.store.get_goal_snapshot(parent_task_id)
            session.close()

            reopened = ChatSession(
                Path(tmp), adapter=_ReplanAdvisorFakeModel(),
                executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True)
            try:
                with patch.object(
                        reopened, "_start_durable_goal",
                        return_value=(True, "")) as starter:
                    resumed = reopened.goal_action({
                        "action": "resume", "message": "continue",
                    })

                self.assertTrue(resumed["ok"])
                self.assertTrue(resumed["adopted"])
                starter.assert_called_once_with(
                    "continue", resume=False, adopted=True)
                self.assertEqual(
                    len(reopened.store.list_tasks(reopened.session_id)), 2)
                self.assertEqual(
                    reopened.store.get_task(parent_task_id), parent_task)
                self.assertEqual(
                    reopened.store.get_goal_snapshot(parent_task_id),
                    parent_snapshot,
                )
                snapshot = reopened.store.get_goal_snapshot(proposal["task_id"])
                self.assertIsNotNone(snapshot)
                self.assertEqual(
                    snapshot["state"]["task_id"], proposal["task_id"])
                self.assertEqual(
                    snapshot["state"]["task_generation"], 1)
            finally:
                reopened.close()

    def test_goal_replan_concurrent_resume_does_not_pause_started_child(self):
        with TemporaryDirectory() as tmp:
            session, _parent_bundle, _proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            barrier = threading.Barrier(2)
            winner_finished = threading.Event()
            original_goal_result = session._goal_result
            results = []
            results_lock = threading.Lock()

            def fake_start(_prompt, *, resume=False, adopted=False):
                self.assertFalse(resume and adopted)
                barrier.wait(timeout=5)
                with session.lock:
                    if not session.busy:
                        session.busy = True
                        winner = True
                    else:
                        winner = False
                if winner:
                    return True, ""
                winner_finished.wait(timeout=5)
                return False, "run could not start"

            def observe_goal_result(ok, **details):
                if details.get("resumed"):
                    winner_finished.set()
                return original_goal_result(ok, **details)

            def call_resume():
                result = session.goal_action({
                    "action": "resume", "message": "continue",
                })
                with results_lock:
                    results.append(result)

            try:
                with patch.object(
                        session, "_start_durable_goal",
                        side_effect=fake_start), patch.object(
                            session, "_goal_result",
                            side_effect=observe_goal_result):
                    threads = [
                        threading.Thread(target=call_resume, daemon=True)
                        for _ in range(2)
                    ]
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join(timeout=5)
                        self.assertFalse(thread.is_alive())

                self.assertEqual(len(results), 2)
                accepted = [item for item in results if item.get("ok")]
                refused = [item for item in results if not item.get("ok")]
                self.assertEqual(len(accepted), 1)
                self.assertEqual(len(refused), 1)
                self.assertEqual(refused[0]["error_code"], "busy")
                self.assertTrue(session.busy)
                self.assertEqual(session._goal["status"], "running")
            finally:
                session.busy = False
                session.close()

    def test_goal_replan_refusal_does_not_overwrite_active_run(self):
        with TemporaryDirectory() as tmp:
            session, _parent_bundle, _proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            try:
                session.busy = True
                with session.lock:
                    session._goal["status"] = "running"
                refused = session._goal_replan_resume_refused({
                    "error": "Goal state changed during replan adoption",
                    "error_code": "replan_state_changed",
                })
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["error_code"], "busy")
                self.assertEqual(session._goal["status"], "running")
                self.assertTrue(session.busy)
            finally:
                session.busy = False
                session.close()

    def test_goal_replan_resume_fails_closed_when_parent_snapshot_changed(self):
        with TemporaryDirectory() as tmp:
            session, parent_bundle, _proposal = self._approved_replan_session(
                tmp, _ReplanAdvisorFakeModel())
            try:
                parent_task_id = parent_bundle.engineer_envelope.task_id
                parent_task = session.store.get_task(parent_task_id)
                parent_snapshot = session.store.get_goal_snapshot(parent_task_id)
                changed = GoalState.from_dict(parent_snapshot["state"])
                changed.beat_count += 1
                changed.revision += 1
                self.assertTrue(
                    session.store.commit_task_turn_with_goal_snapshot(
                        parent_task_id, parent_task["generation"],
                        parent_task["status"], parent_task["checkpoint_ref"],
                        changed.to_dict())
                )

                with patch.object(
                        session, "_start_durable_goal",
                        side_effect=AssertionError("invalid replan restarted")) as starter:
                    refused = session.goal_action({
                        "action": "resume", "message": "continue",
                    })

                self.assertFalse(refused["ok"])
                self.assertEqual(
                    refused["error_code"], "replan_parent_snapshot_mismatch")
                self.assertFalse(starter.called)
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 1)
                self.assertEqual(session._goal["status"], "paused")
            finally:
                session.close()

    def test_goal_replan_resume_rejects_scope_and_profile_mutations(self):
        cases = (
            ("scope_expanded", "replan_tool_scope_expanded"),
            ("profile_missing", "replan_engineer_profile_missing"),
        )
        for mutation, expected_code in cases:
            with self.subTest(mutation=mutation), TemporaryDirectory() as tmp:
                session, _parent_bundle, _proposal = self._approved_replan_session(
                    tmp, _ReplanAdvisorFakeModel())
                try:
                    raw = json.loads(json.dumps(session._goal_proposal))
                    envelope = raw["bundles"][0]["engineer_envelope"]
                    if mutation == "scope_expanded":
                        envelope["tool_allowlist"] = [
                            "read_file", "write_file",
                        ]
                    else:
                        envelope.pop("prompt_profile", None)
                    envelope["envelope_hash"] = ""
                    changed = GoalContractBundle.from_dict(raw["bundles"][0])
                    bundle_set = GoalContractBundleSet((changed,))
                    raw.update(
                        intent_hash=changed.intent_hash,
                        envelope_hash=changed.envelope_hash,
                        handoff_id=changed.handoff_id,
                        bundle_set_hash=bundle_set.bundle_set_hash,
                    )
                    with session.lock:
                        session._goal_proposal = raw
                        self.assertTrue(session._persist_goal_locked())

                    with patch.object(
                            session, "_start_durable_goal",
                            side_effect=AssertionError("invalid replan restarted")) as starter:
                        refused = session.goal_action({
                            "action": "resume", "message": "continue",
                        })

                    self.assertFalse(refused["ok"])
                    self.assertEqual(refused["error_code"], expected_code)
                    self.assertFalse(starter.called)
                    self.assertEqual(
                        len(session.store.list_tasks(session.session_id)), 1)
                finally:
                    session.close()

    def test_goal_replan_tool_failure_proposes_pending_next_generation(self):
        with TemporaryDirectory() as tmp:
            raw_plan = json.dumps(_replan_next_plan(), ensure_ascii=False)
            response = ModelResponse(
                text=raw_plan, input_tokens=17, output_tokens=29,
                finish_reason="stop")
            adapter = OpenAIChatAdapter(
                base_url="https://openai.example/v1",
                model="deepseek-v4.1-flash-1214", api_key="", stream=False)
            calls = []

            def complete(messages, request_context):
                calls.append((list(messages), request_context))
                return response

            adapter.complete_with_context = complete
            session, bundle, _previous = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                forged = session.goal_action({
                    "action": "replan",
                    "failure_classification": "TRANSPORT_ERROR",
                })
                self.assertFalse(forged["ok"])
                self.assertEqual(
                    forged["error_code"], "invalid_replan_request")
                self.assertEqual(calls, [])

                result = session.goal_action({"action": "replan"})
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "needs_review")
                self.assertTrue(result["review_required"])
                self.assertFalse(result["execution_started"])
                self.assertEqual(result["plan"]["classification"], "accepted")
                self.assertEqual(len(calls), 1)
                request = json.loads(calls[0][0][1]["content"])
                self.assertEqual(request["goal_id"], "goal-web")
                self.assertEqual(request["generation"], 2)
                self.assertEqual(request["authorized_tools"], ["read_file"])
                self.assertEqual(
                    request["authorized_paths"], ["workspace/a.txt"])
                self.assertEqual(
                    request["prohibitions"], ["read unauthorized paths"])
                context = request["replan_context"]
                self.assertEqual(context["parent_intent_hash"], bundle.intent_hash)
                self.assertEqual(context["failure_evidence"], [
                    "failure_classification:TOOL_FAILURE",
                    "tool_success:read_file",
                    "verifier:failed-read",
                ])
                self.assertFalse(calls[0][1].allow_tool_calls)
                proposal = result["proposal"]
                self.assertEqual(proposal["status"], "pending")
                self.assertEqual(proposal["goal_id"], "goal-web")
                self.assertEqual(proposal["generation"], 2)
                self.assertEqual(result["replan"], {
                    "failure_classification": "TOOL_FAILURE",
                    "parent_intent_hash": bundle.intent_hash,
                    "parent_generation": 1,
                    "generation": 2,
                })
                stored = session._goal_proposal
                self.assertEqual(stored["proposal_id"], proposal["proposal_id"])
                stored_bundle = stored["bundles"][0]
                self.assertEqual(
                    stored_bundle["intent_slice"]["parent_intent_hash"],
                    bundle.intent_hash)
                self.assertEqual(
                    stored_bundle["intent_slice"]["generation"], 2)
                self.assertEqual(
                    stored_bundle["intent_slice"]["evidence_refs"], [
                        "intent_verified",
                        "failure_classification:TOOL_FAILURE",
                        "tool_success:read_file",
                        "verifier:failed-read",
                    ])
                self.assertEqual(
                    stored_bundle["engineer_envelope"]["tool_allowlist"],
                    ["read_file"])
                self.assertEqual(
                    stored_bundle["engineer_envelope"]["path_allowlist"],
                    ["workspace/a.txt"])
                self.assertEqual(
                    stored_bundle["engineer_envelope"]["acceptance_rubric"][0]
                    ["rubric_id"], "read")
                handoff = stored_bundle["context_handoff"]
                self.assertEqual(handoff["handoff_id"], proposal["handoff_id"])
                self.assertEqual(handoff["source_generation"], 2)
                projected = result["plan"]["bundles"][0]
                self.assertEqual(
                    projected["intent"]["parent_intent_hash"], bundle.intent_hash)
                self.assertEqual(projected["intent"]["generation"], 2)
                self.assertEqual(projected["handoff"]["handoff_id"],
                                 proposal["handoff_id"])
                events = [
                    item for item in session.hub.snapshot()
                    if item.get("kind") == "goal_plan_proposed"
                ]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["status"], "needs_review")
                self.assertEqual(
                    events[0]["replan"]["failure_classification"],
                    "TOOL_FAILURE")
                self.assertNotIn(
                    raw_plan, json.dumps(result, ensure_ascii=False))
                self.assertNotIn(
                    raw_plan, json.dumps(events[0], ensure_ascii=False))

                blocked = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [proposal["task_id"]],
                })
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["error_code"], "proposal_required")
                approved = session.goal_action({
                    "action": "approve_plan", **proposal})
                self.assertTrue(approved["ok"])
                self.assertEqual(session._goal_proposal["status"], "approved")
                self.assertEqual(
                    session.goal_contract_bundle.intent_slice.generation, 2)
                self.assertEqual(
                    session.goal_contract_bundle.intent_slice.parent_intent_hash,
                    bundle.intent_hash)
                self.assertEqual(
                    session.goal_contract_bundle.handoff_id,
                    proposal["handoff_id"])
            finally:
                session.close()

    def test_goal_replan_uses_host_binding_when_adapter_omits_echo(self):
        class _NoBindingEchoAdvisor(_ReplanAdvisorFakeModel):
            def complete_with_context(self, messages, request_context):
                response = super().complete_with_context(
                    messages, request_context)
                payload = json.loads(response.text)
                payload.pop("goal_id")
                payload.pop("generation")
                return ModelResponse(
                    text=json.dumps(payload, ensure_ascii=False),
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    finish_reason=response.finish_reason,
                )

        with TemporaryDirectory() as tmp:
            session, parent_bundle, _previous = self._bound_failed_goal_session(
                tmp, _NoBindingEchoAdvisor())
            try:
                result = session.goal_action({"action": "replan"})
                self.assertTrue(result["ok"])
                self.assertEqual(result["plan"]["classification"], "accepted")
                self.assertEqual(result["proposal"]["goal_id"], "goal-web")
                self.assertEqual(result["proposal"]["generation"], 2)
                stored = session._goal_proposal["bundles"][0]
                self.assertEqual(
                    stored["intent_slice"]["parent_goal_id"], "goal-web")
                self.assertEqual(stored["intent_slice"]["generation"], 2)
                self.assertEqual(
                    stored["intent_slice"]["parent_intent_hash"],
                    parent_bundle.intent_hash,
                )
            finally:
                session.close()

    def test_engineer_batch_recovery_required_allows_reviewed_replan(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel()
            session, bundle, _proposal = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                with session.lock:
                    session._goal.update(
                        status="needs_reconciliation",
                        phase="reconciliation",
                        next_action="reconcile_engineer_batch",
                        can_resume=False,
                        failure_classification=ENGINEER_BATCH_RECOVERY_REQUIRED,
                        reason="engineer batch recovery requires an authoritative receipt",
                    )
                    self.assertTrue(session._persist_goal_locked())

                with patch.object(
                        session, "_goal_start_engineer_batch",
                        side_effect=AssertionError("replan auto-started")) as start:
                    result = session.goal_action({"action": "replan"})

                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "needs_review")
                self.assertTrue(result["review_required"])
                self.assertFalse(result["execution_started"])
                self.assertEqual(
                    result["replan"]["failure_classification"],
                    ENGINEER_BATCH_RECOVERY_REQUIRED)
                self.assertEqual(adapter.calls, 1)
                request = json.loads(adapter.last_messages[1]["content"])
                evidence = request["replan_context"]["failure_evidence"]
                self.assertIn("engineer_batch_recovery_required", evidence)
                self.assertIn(
                    "failure_classification:ENGINEER_BATCH_RECOVERY_REQUIRED",
                    evidence)
                start.assert_not_called()
                self.assertEqual(
                    session._goal_proposal["status"], "pending")
            finally:
                session.close()

    def test_goal_plan_rejects_verifier_evidence_without_host_verifier(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel(
                required_evidence=("verifier:content-marker-check",))
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile("deepseek-v4.1-flash-1214"),
                engineer_prompt_profile=self._engineer_profile(),
                defer_catalog=True,
            )
            try:
                request = {
                    "action": "plan",
                    "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64,
                    "generation": 1,
                    "objective": "读取授权文件",
                    "acceptance": "返回文件内容",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                }
                result = session.goal_action(request)
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["plan"]["classification"], "ADVISOR_PLAN_INVALID")
                self.assertEqual(
                    result["plan"]["reason"],
                    "advisor_plan_authority_violation")
                self.assertIsNone(session._goal_proposal)
                self.assertIsNotNone(adapter.last_messages)
                request_payload = json.loads(adapter.last_messages[1]["content"])
                self.assertFalse(
                    request_payload["output_contract"]["allow_verifier_evidence"])
                session.engineer_batch_verifier = lambda *_args: ()
                accepted = session.goal_action(request)
                self.assertTrue(accepted["ok"])
                self.assertEqual(
                    session._goal_proposal["status"], "pending")
                request_payload = json.loads(adapter.last_messages[1]["content"])
                self.assertTrue(
                    request_payload["output_contract"]["allow_verifier_evidence"])
            finally:
                session.close()

    def test_goal_replan_rejects_unavailable_verifier_evidence_before_persist(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel(
                required_evidence=("verifier:content-marker-check",))
            session, _bundle, parent_proposal = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                before = json.dumps(
                    session._goal_proposal, ensure_ascii=False, sort_keys=True)
                result = session.goal_action({"action": "replan"})
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["plan"]["classification"], "ADVISOR_PLAN_INVALID")
                self.assertEqual(
                    result["plan"]["reason"],
                    "advisor_plan_authority_violation")
                self.assertEqual(
                    json.dumps(session._goal_proposal, ensure_ascii=False,
                               sort_keys=True),
                    before,
                )
                self.assertEqual(
                    session._goal_proposal["proposal_id"],
                    parent_proposal["proposal_id"],
                )
                self.assertEqual(
                    len(session.store.list_tasks(session.session_id)), 1)
                self.assertEqual(adapter.calls, 1)
            finally:
                session.close()

    def test_goal_replan_verifier_requirement_blocks_restart_approval(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel(
                required_evidence=("verifier:content-marker-check",))
            session, _bundle, _parent = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                session.goal_verifier = lambda result: {
                    "verified": True,
                    "evidence_refs": ["verifier:content-marker-check"],
                }
                proposed = session.goal_action({"action": "replan"})
                self.assertTrue(proposed["ok"])
                self.assertEqual(
                    session._goal_proposal["status"], "pending")
                session_id = session.session_id
                proposal = proposed["proposal"]
            finally:
                session.close()
            reopened = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True,
                session_id=session_id,
            )
            try:
                self.assertIsNone(reopened.goal_verifier)
                blocked = reopened.goal_action({
                    "action": "approve_plan", **proposal})
                self.assertFalse(blocked["ok"])
                self.assertEqual(
                    blocked["error_code"], "goal_verifier_required")
                self.assertEqual(
                    reopened._goal_proposal["status"], "pending")
                self.assertIsNone(reopened.goal_contract_bundle)
            finally:
                reopened.close()

    def test_goal_verifier_restores_from_goal_descriptor_and_matches_rubric(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle(
                required_evidence=("verifier:content-marker-check",))
            descriptor = VerifierDescriptor(
                "tests.goal_content_marker", "1",
                _rubric_hash(bundle.engineer_envelope))
            calls = []
            registry = VerifierRegistry()
            registry.register(descriptor, lambda result: (
                calls.append(result) or {
                    "verified": True,
                    "evidence_refs": ["verifier:content-marker-check"],
                }))
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_descriptor=descriptor,
                goal_verifier_registry=registry)
            try:
                first.goal_contract_bundle = bundle
                first.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                first._goal = {
                    "goal_id": bundle.intent_slice.parent_goal_id,
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "beat_count": 0, "generation": 1,
                    "checkpoint_ref": "", "evidence_refs": [],
                    "owner": "user", "run_id": "", "reason": "",
                    "failure_classification": "", "can_resume": True,
                    "execution": None, "task_id": "", "task_status": "",
                    "task_generation": None, "contract_bound": True,
                    "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id, "last_grade": None,
                    "verifier_descriptor": None,
                    "goal_verifier_descriptor": descriptor.to_dict(),
                }
                with first.lock:
                    self.assertTrue(first._persist_goal_locked())
            finally:
                first.close()

            second = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier_registry=registry)
            try:
                self.assertTrue(callable(second.goal_verifier))
                self.assertEqual(second.goal_verifier_descriptor, descriptor)
                self.assertIsNone(second.engineer_batch_verifier)
                self.assertIsNone(second._goal_verifier_capability_error(
                    (bundle,), mode="goal", selected_bundle=bundle))
                verifier, resolved = (
                    second._goal_verifier_binding_for_bundle(bundle))
                self.assertEqual(resolved, descriptor)
                self.assertEqual(verifier(None)["evidence_refs"], [
                    "verifier:content-marker-check"])
                self.assertEqual(len(calls), 1)
                payload = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(
                    payload["goal"]["goal_verifier_descriptor"],
                    descriptor.to_dict())
                self.assertEqual(set(payload["goal"]["goal_verifier_descriptor"]), {
                    "verifier_id", "version", "rubric_hash"})
            finally:
                second.close()

    def test_goal_start_persists_registered_verifier_descriptor(self):
        bundle = self._bundle(
            required_evidence=("verifier:content-marker-check",))
        descriptor = VerifierDescriptor(
            "tests.goal_start", "1",
            _rubric_hash(bundle.engineer_envelope))
        registry = VerifierRegistry()
        registry.register(descriptor, lambda _result: {
            "verified": True,
            "evidence_refs": ["verifier:content-marker-check"],
        })
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier_descriptor=descriptor,
                goal_verifier_registry=registry)
            try:
                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")):
                    result = session.goal_action({
                        "action": "start",
                        "goal_id": bundle.intent_slice.parent_goal_id,
                        "objective": bundle.intent_slice.objective,
                        "acceptance": bundle.intent_slice.acceptance,
                    })
                self.assertTrue(result["ok"])
                self.assertEqual(
                    session._goal["goal_verifier_descriptor"],
                    descriptor.to_dict())
                payload = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(
                    payload["goal"]["goal_verifier_descriptor"],
                    descriptor.to_dict())
            finally:
                session.close()

    def test_replan_goal_verifier_survives_pending_approval_and_adoption(self):
        adapter = _ReplanAdvisorFakeModel(
            required_evidence=("verifier:content-marker-check",))
        with TemporaryDirectory() as probe:
            first_probe, _bundle, _parent = self._bound_failed_goal_session(
                probe, adapter)
            try:
                first_probe.goal_verifier = lambda result: {
                    "verified": True,
                    "evidence_refs": ["verifier:content-marker-check"],
                }
                self.assertTrue(first_probe.goal_action({
                    "action": "replan",
                })["ok"])
                proposed_bundle = GoalContractBundle.from_dict(
                    first_probe._goal_proposal["bundles"][0])
                descriptor = VerifierDescriptor(
                    "tests.replan_content_marker", "1",
                    _rubric_hash(proposed_bundle.engineer_envelope))
            finally:
                first_probe.close()

        calls = []
        registry = VerifierRegistry()
        registry.register(descriptor, lambda result: (
            calls.append(result) or {
                "verified": True,
                "evidence_refs": ["verifier:content-marker-check"],
            }))
        with TemporaryDirectory() as tmp:
            session, _bundle, _parent = self._bound_failed_goal_session(
                tmp, adapter,
                session_options={
                    "goal_verifier_descriptor": descriptor,
                    "goal_verifier_registry": registry,
                })
            try:
                proposed = session.goal_action({"action": "replan"})
                self.assertTrue(proposed["ok"])
                self.assertEqual(
                    session._goal_proposal["goal_verifier_descriptor"],
                    descriptor.to_dict())
                self.assertIsNone(
                    session._goal.get("goal_verifier_descriptor"))
                session_id = session.session_id
                proposal = proposed["proposal"]
                persisted = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(
                    persisted["proposal"]["goal_verifier_descriptor"],
                    descriptor.to_dict())
            finally:
                session.close()

            pending = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True,
                session_id=session_id,
                goal_verifier_registry=registry)
            try:
                self.assertTrue(callable(pending.goal_verifier))
                self.assertEqual(
                    pending.goal_verifier_descriptor, descriptor)
                approved = pending.goal_action({
                    "action": "approve_plan", **proposal,
                })
                self.assertTrue(approved["ok"])
                self.assertEqual(
                    pending._goal_proposal["goal_verifier_descriptor"],
                    descriptor.to_dict())
                self.assertIsNone(
                    pending._goal.get("goal_verifier_descriptor"))
            finally:
                pending.close()

            adopted = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True,
                session_id=session_id,
                goal_verifier_registry=registry)
            try:
                self.assertTrue(callable(adopted.goal_verifier))
                self.assertEqual(
                    adopted.goal_verifier_descriptor, descriptor)
                with patch.object(
                        adopted, "_start_durable_goal",
                        return_value=(True, "")) as starter:
                    resumed = adopted.goal_action({
                        "action": "resume", "message": "continue",
                    })
                self.assertTrue(resumed["ok"])
                self.assertTrue(resumed["adopted"])
                starter.assert_called_once_with(
                    "continue", resume=False, adopted=True)
                self.assertEqual(
                    adopted._goal["goal_verifier_descriptor"],
                    descriptor.to_dict())
                verifier, resolved = (
                    adopted._goal_verifier_binding_for_bundle(
                        adopted.goal_contract_bundle))
                self.assertEqual(resolved, descriptor)
                self.assertEqual(verifier(None)["evidence_refs"], [
                    "verifier:content-marker-check"])
                self.assertEqual(len(calls), 1)
            finally:
                adopted.close()

    def test_goal_plan_binds_model_rubric_through_registered_verifier_factory(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel(
                required_evidence=("verifier:content-marker-check",))
            builds: list[int] = []
            calls: list[object] = []
            factories = self._verifier_factory_registry(builds, calls)
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                defer_catalog=True,
                goal_verifier_factories=factories,
            )
            try:
                proposed = session.goal_action({
                    "action": "plan",
                    "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64,
                    "generation": 1,
                    "objective": "读取授权文件",
                    "acceptance": "返回文件内容",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertTrue(proposed["ok"])
                bundle = GoalContractBundle.from_dict(
                    session._goal_proposal["bundles"][0])
                descriptor = VerifierDescriptor(
                    "tests.goal_factory_marker", "1",
                    _rubric_hash(bundle.engineer_envelope))
                self.assertEqual(
                    session._goal_proposal["goal_verifier_descriptor"],
                    descriptor.to_dict())
                self.assertIsNone(session._goal)
                self.assertIsNone(session.goal_verifier)
                verifier, resolved = (
                    session._goal_verifier_binding_for_bundle(bundle))
                self.assertEqual(resolved, descriptor)
                self.assertTrue(callable(verifier))
                self.assertEqual(
                    verifier(None)["evidence_refs"],
                    ["verifier:content-marker-check"])
                self.assertEqual(builds, [1])
                self.assertEqual(calls, [None])
                proposal = proposed["proposal"]
                session_id = session.session_id
            finally:
                session.close()

            fresh_builds: list[int] = []
            fresh_calls: list[object] = []
            reopened_factories = self._verifier_factory_registry(
                fresh_builds, fresh_calls)
            reopened = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                defer_catalog=True, session_id=session_id,
                goal_verifier_factories=reopened_factories,
            )
            try:
                self.assertTrue(callable(reopened.goal_verifier))
                self.assertEqual(
                    reopened.goal_verifier_descriptor, descriptor)
                self.assertEqual(fresh_builds, [1])
                self.assertEqual(
                    reopened.goal_verifier(None)["evidence_refs"],
                    ["verifier:content-marker-check"])
                self.assertEqual(fresh_calls, [None])
                approved = reopened.goal_action({
                    "action": "approve_plan", **proposal,
                })
                self.assertTrue(approved["ok"])
                self.assertEqual(
                    reopened._goal_proposal["goal_verifier_descriptor"],
                    descriptor.to_dict())
            finally:
                reopened.close()

    def test_session_manager_forwards_factory_to_bound_rubric(self):
        with TemporaryDirectory() as tmp:
            builds: list[int] = []
            calls: list[object] = []
            factories = self._verifier_factory_registry(builds, calls)
            manager = SessionManager(
                Path(tmp), model="deepseek-v4.1-flash-1214",
                base_url="http://mock.invalid/v1",
                goal_verifier_factories=factories)
            try:
                session = manager.active
                bundle = self._bundle(required_evidence=(
                    "verifier:content-marker-check",))
                descriptor = VerifierDescriptor(
                    "tests.goal_factory_marker", "1",
                    _rubric_hash(bundle.engineer_envelope))
                verifier, resolved = (
                    session._goal_verifier_binding_for_bundle(bundle))
                self.assertEqual(resolved, descriptor)
                self.assertTrue(callable(verifier))
                self.assertEqual(
                    verifier(None)["evidence_refs"],
                    ["verifier:content-marker-check"])
                self.assertEqual(builds, [1])
                self.assertEqual(calls, [None])
                # 第二条会话共享宿主工厂声明，但默认各自持有独立注册表。
                second = manager.create("second")
                self.assertIsNot(
                    second.goal_verifier_registry,
                    session.goal_verifier_registry)
                second_verifier, second_descriptor = (
                    second._goal_verifier_binding_for_bundle(bundle))
                self.assertEqual(second_descriptor, descriptor)
                self.assertTrue(callable(second_verifier))
                self.assertEqual(builds, [1, 1])
            finally:
                manager.close_all()

    def test_goal_replan_binds_factory_only_for_generated_bundle(self):
        adapter = _ReplanAdvisorFakeModel(
            required_evidence=("verifier:content-marker-check",))
        with TemporaryDirectory() as tmp:
            builds: list[int] = []
            calls: list[object] = []
            factories = self._verifier_factory_registry(
                builds, calls, verifier_id="tests.replan_factory_marker")
            session, _bundle, _parent = self._bound_failed_goal_session(
                tmp, adapter,
                session_options={"goal_verifier_factories": factories})
            try:
                proposed = session.goal_action({"action": "replan"})
                self.assertTrue(proposed["ok"])
                bundle = GoalContractBundle.from_dict(
                    session._goal_proposal["bundles"][0])
                descriptor = VerifierDescriptor(
                    "tests.replan_factory_marker", "1",
                    _rubric_hash(bundle.engineer_envelope))
                self.assertEqual(
                    session._goal_proposal["goal_verifier_descriptor"],
                    descriptor.to_dict())
                self.assertIsNone(session._goal.get(
                    "goal_verifier_descriptor"))
                self.assertEqual(builds, [1])
                proposal = proposed["proposal"]
                session_id = session.session_id
            finally:
                session.close()

            fresh_builds: list[int] = []
            fresh_calls: list[object] = []
            reopened_factories = self._verifier_factory_registry(
                fresh_builds, fresh_calls,
                verifier_id="tests.replan_factory_marker")
            reopened = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True,
                session_id=session_id,
                goal_verifier_factories=reopened_factories,
            )
            try:
                self.assertTrue(callable(reopened.goal_verifier))
                self.assertEqual(
                    reopened.goal_verifier_descriptor, descriptor)
                self.assertEqual(fresh_builds, [1])
                approved = reopened.goal_action({
                    "action": "approve_plan", **proposal,
                })
                self.assertTrue(approved["ok"])
                self.assertIsNone(
                    reopened._goal.get("goal_verifier_descriptor"))
                self.assertEqual(
                    reopened._goal_proposal["goal_verifier_descriptor"],
                    descriptor.to_dict())
            finally:
                reopened.close()

    def test_verifier_factory_registry_fails_closed_on_ambiguous_or_broken_input(self):
        first = VerifierFactoryRegistry()
        first.register(
            verifier_id="tests.factory", version="1",
            evidence_refs=("verifier:content-marker-check",),
            factory=lambda: (lambda _result: {
                "verified": True,
                "evidence_refs": ["verifier:content-marker-check"],
            }),
        )
        with self.assertRaises(ValueError):
            first.register(
                verifier_id="tests.other", version="1",
                evidence_refs=("verifier:content-marker-check",),
                factory=lambda: (lambda _result: {"verified": False}),
            )
        with self.assertRaises(ValueError):
            first.register(
                verifier_id="tests.invalid", version="1",
                evidence_refs=("read_file_result",),
                factory=lambda: (lambda _result: {"verified": False}),
            )
        rubric_hash = "b" * 64
        descriptor, verifier = first.build(
            required_refs=("verifier:content-marker-check",),
            rubric_hash=rubric_hash,
        )
        self.assertEqual(
            descriptor,
            VerifierDescriptor(
                "tests.factory", "1", rubric_hash))
        self.assertTrue(callable(verifier))
        wrong = VerifierDescriptor("tests.wrong", "1", rubric_hash)
        self.assertIsNone(first.build(
            required_refs=("verifier:content-marker-check",),
            rubric_hash=rubric_hash,
            expected_descriptor=wrong,
        ))
        self.assertIsNone(first.build(
            required_refs=("verifier:unknown",),
            rubric_hash=rubric_hash,
        ))
        self.assertIsNone(first.build(
            required_refs=("verifier:content-marker-check",),
            rubric_hash="not-a-sha256",
        ))

        broken = VerifierFactoryRegistry()

        def explode():
            raise RuntimeError("factory unavailable")

        broken.register(
            verifier_id="tests.broken", version="1",
            evidence_refs=("verifier:content-marker-check",),
            factory=explode,
        )
        self.assertIsNone(broken.build(
            required_refs=("verifier:content-marker-check",),
            rubric_hash=rubric_hash,
        ))

    def test_goal_verifier_factory_preserves_preexisting_registry_callable(self):
        bundle = self._bundle(
            required_evidence=("verifier:content-marker-check",))
        descriptor = VerifierDescriptor(
            "tests.goal_factory_marker", "1",
            _rubric_hash(bundle.engineer_envelope))
        existing_calls: list[object] = []

        def existing(result):
            existing_calls.append(result)
            return {
                "verified": True,
                "evidence_refs": ["verifier:content-marker-check"],
            }

        registry = VerifierRegistry()
        registry.register(descriptor, existing)
        builds: list[int] = []
        calls: list[object] = []
        factories = self._verifier_factory_registry(builds, calls)
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_registry=registry,
                goal_verifier_factories=factories)
            try:
                verifier, resolved = (
                    session._goal_verifier_binding_for_bundle(bundle))
                self.assertIs(verifier, existing)
                self.assertEqual(resolved, descriptor)
                self.assertIs(registry.resolve(descriptor), existing)
                self.assertEqual(builds, [1])
                self.assertEqual(existing_calls, [])
                self.assertEqual(calls, [])
            finally:
                session.close()

    def test_goal_verifier_factory_cannot_replace_persisted_descriptor(self):
        bundle = self._bundle(
            required_evidence=("verifier:content-marker-check",))
        persisted = VerifierDescriptor(
            "tests.persisted_other", "1",
            _rubric_hash(bundle.engineer_envelope))
        with TemporaryDirectory() as tmp:
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                first.goal_contract_bundle = bundle
                first.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                first._goal = {
                    "goal_id": bundle.intent_slice.parent_goal_id,
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "beat_count": 0, "generation": 1,
                    "checkpoint_ref": "", "evidence_refs": [],
                    "owner": "user", "run_id": "", "reason": "",
                    "failure_classification": "", "can_resume": True,
                    "execution": None, "task_id": "", "task_status": "",
                    "task_generation": None, "contract_bound": True,
                    "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id, "last_grade": None,
                    "verifier_descriptor": None,
                    "goal_verifier_descriptor": persisted.to_dict(),
                }
                with first.lock:
                    self.assertTrue(first._persist_goal_locked())
            finally:
                first.close()
            builds: list[int] = []
            calls: list[object] = []
            reopened = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier_factories=(
                    self._verifier_factory_registry(builds, calls)))
            try:
                self.assertIsNone(reopened.goal_verifier)
                verifier, resolved = (
                    reopened._goal_verifier_binding_for_bundle(bundle))
                self.assertIsNone(verifier)
                self.assertEqual(resolved, persisted)
                self.assertEqual(
                    reopened._goal["goal_verifier_descriptor"],
                    persisted.to_dict())
                self.assertIsNone(reopened.goal_verifier_registry.resolve(
                    persisted))
                blocked = reopened._goal_verifier_capability_error(
                    (bundle,), mode="goal", selected_bundle=bundle)
                self.assertIsNotNone(blocked)
                self.assertEqual(
                    blocked["error_code"], "goal_verifier_required")
                self.assertEqual(calls, [])
            finally:
                reopened.close()

    def test_goal_verifier_factory_rejects_descriptor_with_wrong_rubric_hash(self):
        bundle = self._bundle(
            required_evidence=("verifier:content-marker-check",))

        class _WrongHashFactories:
            def __init__(self) -> None:
                self.builds = 0

            def build(self, *, required_refs, rubric_hash,
                      expected_descriptor=None):
                self.builds += 1
                return (
                    VerifierDescriptor("tests.wrong", "1", "c" * 64),
                    lambda _result: {
                        "verified": True,
                        "evidence_refs": ["verifier:content-marker-check"],
                    },
                )

        factories = _WrongHashFactories()
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_factories=factories)
            try:
                verifier, resolved = (
                    session._goal_verifier_binding_for_bundle(bundle))
                self.assertIsNone(verifier)
                self.assertIsNone(resolved)
                self.assertEqual(factories.builds, 1)
                self.assertIsNone(session.goal_verifier_registry.resolve(
                    VerifierDescriptor("tests.wrong", "1", "c" * 64)))
                blocked = session._goal_verifier_capability_error(
                    (bundle,), mode="goal", selected_bundle=bundle)
                self.assertIsNotNone(blocked)
                self.assertEqual(
                    blocked["error_code"], "goal_verifier_required")
            finally:
                session.close()

    def test_goal_verifier_descriptor_mismatch_fails_closed_before_call(self):
        bundle = self._bundle(required_evidence=("verifier:original",))
        other = self._bundle(
            "other-rubric", required_evidence=("verifier:changed",))
        descriptor = VerifierDescriptor(
            "tests.goal_mismatch", "1",
            _rubric_hash(bundle.engineer_envelope))
        calls = []
        registry = VerifierRegistry()
        registry.register(descriptor, lambda result: (
            calls.append(result) or {
                "verified": True,
                "evidence_refs": ["verifier:original"],
            }))
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_descriptor=descriptor,
                goal_verifier_registry=registry)
            try:
                blocked = session._goal_verifier_capability_error(
                    (other,), mode="goal", selected_bundle=other)
                self.assertIsNotNone(blocked)
                self.assertEqual(
                    blocked["error_code"], "goal_verifier_required")
                decision = WebGoalTaskAdapter(
                    session, goal_id="goal-web", prompt="continue",
                    contract_bundle=other).handle_result(RunResult(
                        status=RunStatus.COMPLETED, messages=[], turns=1,
                        tool_calls=(), tool_results=()))
                self.assertEqual(decision.status, "paused")
                self.assertEqual(decision.reason, "awaiting_verification")
                self.assertEqual(calls, [])
            finally:
                session.close()

    def test_goal_verifier_selects_descriptor_by_current_contract_binding(self):
        parent = self._bundle("parent-task")
        proposed = self._bundle("proposed-task")
        parent_descriptor = VerifierDescriptor(
            "tests.parent", "1", _rubric_hash(parent.engineer_envelope))
        proposed_descriptor = VerifierDescriptor(
            "tests.proposed", "1", _rubric_hash(proposed.engineer_envelope))
        registry = VerifierRegistry()
        registry.register(parent_descriptor, lambda _result: {"parent": True})
        registry.register(
            proposed_descriptor, lambda _result: {"proposed": True})
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_registry=registry)
            try:
                session.goal_contract_bundle = parent
                session._goal = {
                    "goal_id": parent.intent_slice.parent_goal_id,
                    "intent_hash": parent.intent_hash,
                    "envelope_hash": parent.envelope_hash,
                    "handoff_id": parent.handoff_id,
                    "goal_verifier_descriptor": parent_descriptor.to_dict(),
                }
                session._goal_proposal = {
                    "task_id": proposed.engineer_envelope.task_id,
                    "bundles": [proposed.to_dict()],
                    "goal_verifier_descriptor": (
                        proposed_descriptor.to_dict()),
                }
                parent_verifier, resolved_parent = (
                    session._goal_verifier_binding_for_bundle(parent))
                proposed_verifier, resolved_proposed = (
                    session._goal_verifier_binding_for_bundle(proposed))
                self.assertEqual(resolved_parent, parent_descriptor)
                self.assertEqual(resolved_proposed, proposed_descriptor)
                self.assertEqual(parent_verifier(None), {"parent": True})
                self.assertEqual(
                    proposed_verifier(None), {"proposed": True})
            finally:
                session.close()

    def test_goal_verifier_snapshot_cannot_cross_contract_on_same_rubric(self):
        parent = self._bundle("parent-task")
        parent_intent = parent.intent_slice
        replan_intent = IntentSlice(
            intent_id="intent-web-replan",
            parent_goal_id=parent_intent.parent_goal_id,
            parent_intent_hash=parent_intent.intent_hash,
            step_id="step-2",
            objective=parent_intent.objective,
            authorization_scope=parent_intent.authorization_scope,
            prohibitions=parent_intent.prohibitions,
            acceptance=parent_intent.acceptance,
            status="verified",
            evidence_refs=("intent_verified",),
            generation=parent_intent.generation + 1,
        )
        parent_envelope = parent.engineer_envelope
        replan = GoalContractBundle(
            replan_intent,
            EngineerTaskEnvelope(
                task_id="replan-task",
                goal_id=replan_intent.parent_goal_id,
                generation=replan_intent.generation,
                intent_slice=replan_intent,
                tool_allowlist=parent_envelope.tool_allowlist,
                path_allowlist=parent_envelope.path_allowlist,
                acceptance_rubric=parent_envelope.acceptance_rubric,
                required_evidence=parent_envelope.required_evidence,
                report_schema=parent_envelope.report_schema,
                prompt_profile=parent_envelope.prompt_profile,
                budget_contract=parent_envelope.budget_contract,
            ),
        )
        self.assertEqual(
            _rubric_hash(parent.engineer_envelope),
            _rubric_hash(replan.engineer_envelope),
        )
        self.assertNotEqual(
            parent.engineer_envelope.task_id,
            replan.engineer_envelope.task_id,
        )
        self.assertNotEqual(parent.envelope_hash, replan.envelope_hash)
        parent_descriptor = VerifierDescriptor(
            "tests.parent_only", "1",
            _rubric_hash(parent.engineer_envelope),
        )
        registry = VerifierRegistry()
        registry.register(parent_descriptor, lambda _result: {"parent": True})
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_registry=registry)
            try:
                session.goal_contract_bundle = parent
                session._goal = {
                    "goal_id": parent.intent_slice.parent_goal_id,
                    "intent_hash": parent.intent_hash,
                    "envelope_hash": parent.envelope_hash,
                    "handoff_id": parent.handoff_id,
                    "goal_verifier_descriptor": parent_descriptor.to_dict(),
                }
                self.assertEqual(
                    session._goal_verifier_binding_for_bundle(parent),
                    (registry.resolve(parent_descriptor), parent_descriptor),
                )
                session.goal_contract_bundle = replan
                self.assertEqual(
                    session._goal_verifier_binding_for_bundle(replan),
                    (None, None),
                )
            finally:
                session.close()

    def test_persisted_goal_verifier_blocks_raw_callable_bypass(self):
        bundle = self._bundle(
            required_evidence=("verifier:content-marker-check",))
        descriptor = VerifierDescriptor(
            "tests.persisted_goal", "1",
            _rubric_hash(bundle.engineer_envelope),
        )
        registered_calls = []
        registered = lambda result: (
            registered_calls.append(result) or {
                "verified": True,
                "evidence_refs": ["verifier:content-marker-check"],
            }
        )
        registry = VerifierRegistry()
        registry.register(descriptor, registered)
        wrong_calls = []
        with TemporaryDirectory() as tmp:
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_descriptor=descriptor,
                goal_verifier_registry=registry)
            try:
                first.goal_contract_bundle = bundle
                first.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                first._goal = {
                    "goal_id": bundle.intent_slice.parent_goal_id,
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "beat_count": 0, "generation": 1,
                    "checkpoint_ref": "", "evidence_refs": [],
                    "owner": "user", "run_id": "", "reason": "",
                    "failure_classification": "", "can_resume": True,
                    "execution": None, "task_id": "", "task_status": "",
                    "task_generation": None, "contract_bound": True,
                    "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id, "last_grade": None,
                    "verifier_descriptor": None,
                    "goal_verifier_descriptor": descriptor.to_dict(),
                }
                with first.lock:
                    self.assertTrue(first._persist_goal_locked())
            finally:
                first.close()
            reopened = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier=lambda result: (
                    wrong_calls.append(result) or {
                        "verified": False,
                        "evidence_refs": [],
                    }
                ),
                goal_verifier_registry=registry,
            )
            try:
                verifier, resolved = (
                    reopened._goal_verifier_binding_for_bundle(bundle))
                self.assertIs(verifier, registered)
                self.assertEqual(resolved, descriptor)
                self.assertIs(reopened.goal_verifier, registered)
                self.assertEqual(
                    reopened.goal_verifier_descriptor, descriptor)
                decision = WebGoalTaskAdapter(
                    reopened, goal_id="goal-web", prompt="continue",
                    contract_bundle=bundle).handle_result(RunResult(
                        status=RunStatus.COMPLETED, messages=[], turns=1,
                        tool_calls=(), tool_results=()))
                self.assertEqual(decision.status, "completed")
                self.assertEqual(wrong_calls, [])
                self.assertEqual(len(registered_calls), 1)
            finally:
                reopened.close()

    def test_approved_replan_adoption_keeps_descriptor_with_raw_callable(self):
        adapter = _ReplanAdvisorFakeModel()
        with TemporaryDirectory() as probe:
            probe_session, _bundle, _parent = self._bound_failed_goal_session(
                probe, adapter)
            try:
                probe_session.goal_verifier = lambda _result: {
                    "verified": True,
                    "evidence_refs": ["tool_success"],
                }
                proposed = probe_session.goal_action({"action": "replan"})
                self.assertTrue(proposed["ok"])
                proposed_bundle = GoalContractBundle.from_dict(
                    probe_session._goal_proposal["bundles"][0])
                descriptor = VerifierDescriptor(
                    "tests.approved_replan", "1",
                    _rubric_hash(proposed_bundle.engineer_envelope),
                )
            finally:
                probe_session.close()
        registry = VerifierRegistry()
        registered_calls = []
        registered = lambda result: (
            registered_calls.append(result) or {
                "verified": True,
                "evidence_refs": ["tool_success"],
            }
        )
        registry.register(descriptor, registered)
        wrong_calls = []
        with TemporaryDirectory() as tmp:
            session, _parent_bundle, _parent = self._bound_failed_goal_session(
                tmp, adapter,
                session_options={
                    "goal_verifier_descriptor": descriptor,
                    "goal_verifier_registry": registry,
                })
            try:
                proposed = session.goal_action({"action": "replan"})
                self.assertTrue(proposed["ok"])
                approved = session.goal_action({
                    "action": "approve_plan", **proposed["proposal"],
                })
                self.assertTrue(approved["ok"])
                session_id = session.session_id
            finally:
                session.close()
            reopened = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True,
                session_id=session_id,
                goal_verifier=lambda result: (
                    wrong_calls.append(result) or {
                        "verified": False,
                        "evidence_refs": [],
                    }
                ),
                goal_verifier_registry=registry,
            )
            try:
                self.assertIs(reopened.goal_verifier, registered)
                with patch.object(
                        reopened, "_start_durable_goal",
                        return_value=(True, "")):
                    resumed = reopened.goal_action({
                        "action": "resume", "message": "continue",
                    })
                self.assertTrue(resumed["ok"])
                self.assertTrue(resumed["adopted"])
                self.assertEqual(
                    reopened._goal["goal_verifier_descriptor"],
                    descriptor.to_dict(),
                )
                self.assertEqual(
                    reopened._goal_proposal["goal_verifier_descriptor"],
                    descriptor.to_dict(),
                )
                verifier, resolved = (
                    reopened._goal_verifier_binding_for_bundle(
                        reopened.goal_contract_bundle))
                self.assertIs(verifier, registered)
                self.assertEqual(resolved, descriptor)
                self.assertEqual(wrong_calls, [])
                self.assertEqual(registered_calls, [])
            finally:
                reopened.close()

    def test_goal_start_keeps_persisted_descriptor_with_raw_callable(self):
        bundle = self._bundle(
            required_evidence=("verifier:content-marker-check",))
        descriptor = VerifierDescriptor(
            "tests.start_preserved", "1",
            _rubric_hash(bundle.engineer_envelope),
        )
        registry = VerifierRegistry()
        registered = lambda _result: {
            "verified": True,
            "evidence_refs": ["verifier:content-marker-check"],
        }
        registry.register(descriptor, registered)
        wrong_calls = []
        with TemporaryDirectory() as tmp:
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_descriptor=descriptor,
                goal_verifier_registry=registry)
            try:
                first.goal_contract_bundle = bundle
                first.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                first._goal = {
                    "goal_id": bundle.intent_slice.parent_goal_id,
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "beat_count": 0, "generation": 1,
                    "checkpoint_ref": "", "evidence_refs": [],
                    "owner": "user", "run_id": "", "reason": "",
                    "failure_classification": "", "can_resume": True,
                    "execution": None, "task_id": "", "task_status": "",
                    "task_generation": None, "contract_bound": True,
                    "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id, "last_grade": None,
                    "verifier_descriptor": None,
                    "goal_verifier_descriptor": descriptor.to_dict(),
                }
                with first.lock:
                    self.assertTrue(first._persist_goal_locked())
            finally:
                first.close()
            reopened = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier=lambda result: (
                    wrong_calls.append(result) or {
                        "verified": False,
                        "evidence_refs": [],
                    }
                ),
                goal_verifier_registry=registry,
            )
            try:
                with patch.object(
                        reopened, "_start_durable_goal",
                        return_value=(True, "")):
                    started = reopened.goal_action({
                        "action": "start",
                        "goal_id": bundle.intent_slice.parent_goal_id,
                        "objective": bundle.intent_slice.objective,
                        "acceptance": bundle.intent_slice.acceptance,
                    })
                self.assertTrue(started["ok"])
                self.assertEqual(
                    reopened._goal["goal_verifier_descriptor"],
                    descriptor.to_dict(),
                )
                self.assertIs(reopened.goal_verifier, registered)
                self.assertEqual(
                    reopened.goal_verifier_descriptor, descriptor)
                self.assertEqual(wrong_calls, [])
                payload = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(
                    payload["goal"]["goal_verifier_descriptor"],
                    descriptor.to_dict(),
                )
            finally:
                reopened.close()

    def test_goal_verifier_registry_failures_cannot_install_invalid_callable(self):
        bundle = self._bundle(
            required_evidence=("verifier:content-marker-check",))
        descriptor = VerifierDescriptor(
            "tests.broken_registry", "1",
            _rubric_hash(bundle.engineer_envelope),
        )

        class _RaisingRegistry:
            def resolve(self, _descriptor):
                raise RuntimeError("registry unavailable")

        class _NonCallableRegistry:
            def resolve(self, _descriptor):
                return "not-a-callable"

        for name, registry in (
                ("raises", _RaisingRegistry()),
                ("non-callable", _NonCallableRegistry())):
            with self.subTest(registry=name), TemporaryDirectory() as tmp:
                session = ChatSession(
                    Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                    goal_contract_bundle=bundle,
                    goal_verifier_descriptor=descriptor,
                    goal_verifier_registry=registry)
                try:
                    self.assertIsNone(session.goal_verifier)
                    self.assertEqual(
                        session.goal_verifier_descriptor, descriptor)
                    blocked = session._goal_verifier_capability_error(
                        (bundle,), mode="goal", selected_bundle=bundle)
                    self.assertIsNotNone(blocked)
                    self.assertEqual(
                        blocked["error_code"], "goal_verifier_required")
                    decision = WebGoalTaskAdapter(
                        session, goal_id="goal-web", prompt="continue",
                        contract_bundle=bundle).handle_result(RunResult(
                            status=RunStatus.COMPLETED, messages=[], turns=1,
                            tool_calls=(), tool_results=()))
                    self.assertEqual(decision.status, "paused")
                    self.assertEqual(
                        decision.reason, "awaiting_verification")
                finally:
                    session.close()

    def test_corrupt_goal_and_proposal_verifier_descriptors_fail_closed(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle(
                required_evidence=("verifier:content-marker-check",))
            descriptor = VerifierDescriptor(
                "tests.goal_corrupt", "1",
                _rubric_hash(bundle.engineer_envelope))
            registry = VerifierRegistry()
            registry.register(descriptor, lambda result: {
                "verified": True,
                "evidence_refs": ["verifier:content-marker-check"],
            })
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_verifier_descriptor=descriptor,
                goal_verifier_registry=registry)
            try:
                first.goal_contract_bundle = bundle
                first._goal = {
                    "goal_id": bundle.intent_slice.parent_goal_id,
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "beat_count": 0, "generation": 1,
                    "checkpoint_ref": "", "evidence_refs": [],
                    "owner": "user", "run_id": "", "reason": "",
                    "failure_classification": "", "can_resume": True,
                    "execution": None, "task_id": "", "task_status": "",
                    "task_generation": None, "contract_bound": True,
                    "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id, "last_grade": None,
                    "verifier_descriptor": None,
                    "goal_verifier_descriptor": descriptor.to_dict(),
                }
                with first.lock:
                    self.assertTrue(first._persist_goal_locked())
                path = Path(tmp) / "journal" / "goal.json"
                payload = json.loads(path.read_text(encoding="utf-8"))
                payload["goal"]["goal_verifier_descriptor"] = {
                    "verifier_id": descriptor.verifier_id,
                    "version": descriptor.version,
                    "rubric_hash": descriptor.rubric_hash,
                    "callable": "must-not-load",
                }
                path.write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            finally:
                first.close()
            reopened = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                goal_verifier_registry=registry)
            try:
                self.assertIsNone(reopened.goal_verifier)
                wrong_calls = []
                reopened.goal_verifier = lambda result: (
                    wrong_calls.append(result) or {"verified": True}
                )
                self.assertEqual(
                    reopened._goal_verifier_binding_for_bundle(bundle),
                    (None, None),
                )
                self.assertEqual(wrong_calls, [])
                blocked = reopened._goal_verifier_capability_error(
                    (bundle,), mode="goal", selected_bundle=bundle)
                self.assertIsNotNone(blocked)
                self.assertEqual(
                    blocked["error_code"], "goal_verifier_required")
            finally:
                reopened.close()

        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel(
                required_evidence=("verifier:content-marker-check",))
            session, _bundle, _parent = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                session.goal_verifier = lambda result: {
                    "verified": True,
                    "evidence_refs": ["verifier:content-marker-check"],
                }
                proposed = session.goal_action({"action": "replan"})
                self.assertTrue(proposed["ok"])
                proposed_bundle = GoalContractBundle.from_dict(
                    session._goal_proposal["bundles"][0])
                session._goal_proposal["goal_verifier_descriptor"] = {
                    "invalid": True,
                }
                wrong_calls = []
                session.goal_verifier = lambda result: (
                    wrong_calls.append(result) or {"verified": True}
                )
                self.assertEqual(
                    session._goal_verifier_binding_for_bundle(proposed_bundle),
                    (None, None),
                )
                self.assertEqual(wrong_calls, [])
                path = Path(tmp) / "journal" / "goal.json"
                payload = json.loads(path.read_text(encoding="utf-8"))
                payload["proposal"]["goal_verifier_descriptor"] = {
                    "invalid": True,
                }
                path.write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                session_id = session.session_id
                proposal = proposed["proposal"]
            finally:
                session.close()
            reopened = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True,
                session_id=session_id)
            try:
                self.assertIsNone(reopened._goal_proposal)
                blocked = reopened.goal_action({
                    "action": "approve_plan", **proposal,
                })
                self.assertFalse(blocked["ok"])
                self.assertEqual(
                    blocked["error_code"], "proposal_unavailable")
            finally:
                reopened.close()

    def test_goal_replan_keeps_verifier_evidence_when_verifier_is_available(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel(
                required_evidence=("verifier:content-marker-check",))
            session, _bundle, _parent = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                session.goal_verifier = lambda result: {
                    "verified": True,
                    "evidence_refs": ["verifier:content-marker-check"],
                }
                proposed = session.goal_action({"action": "replan"})
                self.assertTrue(proposed["ok"])
                proposal = proposed["proposal"]
                approved = session.goal_action({
                    "action": "approve_plan", **proposal})
                self.assertTrue(approved["ok"])
                with patch.object(
                        session, "_start_durable_goal",
                        return_value=(True, "")) as starter:
                    resumed = session.goal_action({
                        "action": "resume", "message": "continue"})
                self.assertTrue(resumed["ok"])
                self.assertTrue(resumed["adopted"])
                starter.assert_called_once_with(
                    "continue", resume=False, adopted=True)
                rubric = (
                    session.goal_contract_bundle.engineer_envelope
                    .acceptance_rubric[0]
                )
                self.assertEqual(
                    rubric.required_evidence,
                    ("verifier:content-marker-check",),
                )
            finally:
                session.close()

    def test_start_engineer_batch_requires_batch_verifier_not_goal_verifier(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "batch-verifier-only-goal", profile,
                required_evidence=("verifier:content-marker-check",))
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (bundle,))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.goal_verifier = lambda result: {
                    "verified": True,
                    "evidence_refs": ["verifier:content-marker-check"],
                }
                session.busy = True
                session.active_run_id = "parent-run"
                request = {
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                }
                blocked = session.goal_action(request)
                self.assertFalse(blocked["ok"])
                self.assertEqual(
                    blocked["error_code"],
                    "engineer_batch_verifier_required",
                )
                self.assertEqual(bridge.calls, [])
                self.assertEqual(
                    session.store.list_engineer_batches(session.session_id), [])
                self.assertIsNone(session._pending_engineer_batch)

                session.engineer_batch_verifier = lambda *_args: ()
                accepted = session.goal_action(request)
                self.assertTrue(accepted["ok"])
                self.assertEqual(len(bridge.calls), 1)
                self.assertEqual(
                    len(session.store.list_engineer_batches(session.session_id)),
                    1,
                )
            finally:
                session.close()

    def test_goal_recover_requires_verifier_before_generation_change(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "goal-recover-verifier-gate", profile,
                required_evidence=("verifier:content-marker-check",))
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet(
                    (bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "status": "paused", "phase": "paused",
                    "next_action": "recover", "generation": 1,
                    "can_resume": True, "reason": "",
                    "contract_bound": True,
                }
                with patch.object(
                        session, "recover_session",
                        side_effect=AssertionError("missing verifier recovered")) as recover, \
                        patch.object(
                            session, "_start_durable_goal",
                            side_effect=AssertionError(
                                "missing verifier started Goal")) as starter:
                    blocked = session.goal_action({
                        "action": "recover", "owner": "verifier-gate",
                    })
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["error_code"], "verifier_required")
                self.assertEqual(session._goal["generation"], 1)
                self.assertEqual(session._goal["status"], "paused")
                recover.assert_not_called()
                starter.assert_not_called()

                session.engineer_batch_verifier = lambda *_args: ()
                with patch.object(
                        session, "recover_session",
                        return_value={
                            "ok": False,
                            "error": "nothing to recover",
                            "recovery": {"can_recover": False},
                        }), patch.object(
                            session, "_start_durable_goal",
                            return_value=(True, "")) as starter:
                    accepted = session.goal_action({
                        "action": "recover", "owner": "verifier-gate",
                    })
                self.assertTrue(accepted["ok"])
                self.assertEqual(accepted["goal"]["generation"], 2)
                self.assertEqual(accepted["goal"]["status"], "running")
                starter.assert_called_once_with(
                    bundle.intent_slice.objective, resume=True)
            finally:
                session.close()

    def test_goal_recover_blocks_terminal_marker_promotion_without_verifier(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "goal-recover-terminal-marker", profile,
                required_evidence=("verifier:content-marker-check",),
                budget_contract=EngineerBudgetContract(max_model_tokens=111),
            )
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (bundle,))
                session._goal.update(
                    status="paused", phase="paused", next_action="recover",
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                )
                task_id = bundle.engineer_envelope.task_id
                batch_id = "batch-recover-verifier"
                session.store.create_engineer_batch(
                    session.session_id, batch_id, proposal["goal_id"],
                    "parent-run", proposal["proposal_id"],
                    proposal["bundle_set_hash"], [task_id],
                    status="starting",
                    runtime_config={"per_engineer_limits": {
                        task_id: {
                            "max_model_tokens": 222,
                            "max_request_attempts": None,
                        },
                    }},
                )
                session.store.update_engineer_batch(
                    session.session_id, batch_id, "running",
                    children=[{
                        "child_id": "child-recover-verifier",
                        "task_id": task_id,
                        "generation": bundle.engineer_envelope.generation,
                        "envelope_hash": bundle.envelope_hash,
                        "prompt_profile_id": profile.prompt_id,
                        "prompt_profile_version": profile.prompt_version,
                        "prompt_profile_model_id": profile.model_id,
                        "prompt_profile_template_sha256":
                            profile.template_sha256,
                        "status": "running",
                    }], expected_status="starting",
                )
                session.store.record_engineer_terminal_marker(
                    session.session_id, batch_id,
                    "child-recover-verifier", task_id,
                    bundle.engineer_envelope.generation,
                    bundle.envelope_hash, "completed",
                    "child-run-recover-verifier", [],
                )
                before_batch = session.store.get_engineer_batch(batch_id)
                before_goal = dict(session._goal)
                with patch.object(
                        session, "_promote_engineer_terminal_markers",
                        wraps=session._promote_engineer_terminal_markers
                ) as promote, patch.object(
                        session, "recover_session",
                        side_effect=AssertionError(
                            "missing verifier recovered")):
                    blocked = session.goal_action({
                        "action": "recover", "owner": "verifier-gate",
                    })
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["error_code"], "verifier_required")
                promote.assert_not_called()
                self.assertEqual(
                    session.store.get_engineer_batch(batch_id), before_batch)
                self.assertEqual(session._goal, before_goal)
            finally:
                session.close()

    def test_goal_recover_non_runner_status_skips_verifier_gate(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "goal-recover-running-no-verifier", profile,
                required_evidence=("verifier:content-marker-check",))
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet(
                    (bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "status": "running", "phase": "model_run",
                    "next_action": "model_run", "generation": 1,
                    "can_resume": False, "reason": "",
                    "contract_bound": True,
                }
                with patch.object(
                        session, "recover_session",
                        return_value={
                            "ok": True,
                            "recovery": {"kind": "session"},
                        }) as recover, patch.object(
                            session, "_start_durable_goal",
                            side_effect=AssertionError(
                                "non-runner started Goal")) as starter:
                    recovered = session.goal_action({
                        "action": "recover", "owner": "running-test",
                    })
                self.assertTrue(recovered["ok"])
                self.assertNotEqual(
                    recovered.get("error_code"), "verifier_required")
                recover.assert_called_once_with()
                starter.assert_not_called()
                self.assertEqual(recovered["goal"]["generation"], 2)
                self.assertEqual(recovered["goal"]["status"], "recovered")
            finally:
                session.close()

    def test_goal_continue_after_reconciliation_requires_verifier_before_commit(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "manual-goal-reconcile-verifier", profile,
                required_evidence=("verifier:content-marker-check",))
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet(
                    (bundle,))
                task_id = bundle.engineer_envelope.task_id
                checkpoint = "cp-reconcile-verifier"
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:"
                    f"{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="needs_reconciliation",
                    checkpoint_ref=checkpoint)
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile",
                    reason="runtime_start_intent",
                    intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash,
                    handoff_id=bundle.handoff_id,
                    task_id=task_id, task_generation=1,
                    pending_task_start={
                        "task_id": task_id, "generation": 1,
                        "checkpoint_ref": checkpoint,
                        "reason": "runtime_start_intent",
                    },
                )
                state_path = session.journal_dir / "goal-state.json"
                state_path.write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False),
                    encoding="utf-8")
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation",
                    "phase": "reconciliation",
                    "next_action": "reconcile", "can_resume": False,
                    "reason": "runtime_start_intent",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "needs_reconciliation",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                }
                request = {
                    "action": "continue_after_reconciliation",
                    "confirmed": True,
                    "evidence": "operator confirmed read-only result",
                }
                with patch.object(
                        session, "_start_durable_goal",
                        side_effect=AssertionError(
                            "missing verifier started model")):
                    blocked = session.goal_action(request)
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["error_code"], "verifier_required")
                self.assertEqual(
                    session.store.get_task(task_id)["status"],
                    "needs_reconciliation",
                )
                self.assertEqual(
                    GoalState.from_dict(json.loads(
                        state_path.read_text(encoding="utf-8"))).to_dict(),
                    state.to_dict(),
                )
                self.assertEqual(
                    session._goal["status"], "needs_reconciliation")

                session.engineer_batch_verifier = lambda *_args: ()
                with patch.object(
                        session, "_start_durable_goal",
                        side_effect=AssertionError(
                            "reconciliation must not start model")):
                    accepted = session.goal_action(request)
                self.assertTrue(accepted["ok"])
                self.assertTrue(accepted["ready_for_recovery"])
                self.assertEqual(
                    session.store.get_task(task_id)["status"], "queued")
                self.assertEqual(session._goal["status"], "paused")
                self.assertEqual(session._goal["next_action"], "recover")
            finally:
                session.close()

    def test_goal_replan_blocks_safety_and_host_intent_classes_before_model(self):
        cases = {
            "MODEL_REFUSAL": ("safety", "report_refusal"),
            "PROVIDER_CONTENT_FILTER": ("safety", "report_provider_filter"),
            "MISSING_AUTHORIZATION": (
                "authorization", "request_authorization"),
            "AMBIGUOUS_REQUEST": (
                "clarification", "request_clarification"),
            "PROVIDER_CAPACITY": (
                "provider_capacity", "wait_for_provider_capacity"),
        }
        for classification, (phase, route_action) in cases.items():
            with self.subTest(classification=classification), \
                    TemporaryDirectory() as tmp:
                adapter = _ReplanAdvisorFakeModel()
                session, _bundle, previous = self._bound_failed_goal_session(
                    tmp, adapter, classification=classification)
                try:
                    result = session.goal_action({"action": "replan"})
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(
                        result["plan"]["classification"], classification)
                    self.assertEqual(result["plan"]["bundles"], [])
                    self.assertEqual(result["phase"], phase)
                    self.assertEqual(result["next_action"], route_action)
                    self.assertEqual(result["route_action"], route_action)
                    self.assertEqual(adapter.calls, 0)
                    self.assertEqual(
                        session._goal_proposal["status"], "approved")
                    self.assertEqual(
                        session._goal_proposal["proposal_id"],
                        previous["proposal_id"])
                    self.assertEqual(
                        session.goal_snapshot()["goal"]
                        ["failure_classification"],
                        classification)
                finally:
                    session.close()

    def test_goal_replan_requires_server_classification_and_bound_contract(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel()
            session, bundle, _previous = self._bound_failed_goal_session(
                tmp, adapter, classification="")
            try:
                missing = session.goal_action({"action": "replan"})
                self.assertFalse(missing["ok"])
                self.assertEqual(
                    missing["error_code"], "replan_not_available")
                session._goal["failure_classification"] = "tool_failure"
                invalid = session.goal_action({"action": "replan"})
                self.assertFalse(invalid["ok"])
                self.assertEqual(
                    invalid["error_code"], "replan_not_available")
                session._goal["failure_classification"] = "TOOL_FAILURE"
                session.goal_contract_bundle = None
                unbound = session.goal_action({"action": "replan"})
                self.assertFalse(unbound["ok"])
                self.assertEqual(
                    unbound["error_code"], "goal_contract_required")
                session.goal_contract_bundle = bundle
                unsupported = session.goal_action({
                    "action": "replan", "objective": "改写总目标"})
                self.assertFalse(unsupported["ok"])
                self.assertEqual(
                    unsupported["error_code"], "invalid_replan_request")
                session.busy = True
                busy = session.goal_action({"action": "replan"})
                self.assertFalse(busy["ok"])
                self.assertEqual(busy["error_code"], "busy")
                session.busy = False
                session._goal["goal_id"] = "other-goal"
                mismatched = session.goal_action({"action": "replan"})
                self.assertFalse(mismatched["ok"])
                self.assertEqual(
                    mismatched["error_code"], "goal_binding_mismatch")
                self.assertEqual(adapter.calls, 0)
            finally:
                session.close()

    def test_goal_replan_rejects_authorization_expansion_without_replacing_proposal(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel(paths=("workspace/b.txt",))
            session, _bundle, previous = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                result = session.goal_action({"action": "replan"})
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(
                    result["plan"]["classification"], "ADVISOR_PLAN_INVALID")
                self.assertEqual(result["plan"]["bundles"], [])
                self.assertNotIn("proposal", result)
                self.assertEqual(adapter.calls, 1)
                self.assertEqual(
                    session._goal_proposal["status"], "approved")
                self.assertEqual(
                    session._goal_proposal["proposal_id"],
                    previous["proposal_id"])
            finally:
                session.close()

    def test_goal_replan_pending_proposal_survives_restart(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel()
            session, bundle, _previous = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                created = session.goal_action({"action": "replan"})
                self.assertTrue(created["ok"])
                proposal = created["proposal"]
                stored_hash = session._goal_proposal["bundle_set_hash"]
                session_id = session.session_id
            finally:
                session.close()
            (Path(tmp) / "journal" / "goal-state.json").write_text(
                json.dumps({
                    "goal_id": "goal-web",
                    "failure_classification": "TOOL_FAILURE",
                }), encoding="utf-8")
            reopened = ChatSession(
                Path(tmp), adapter=_ReplanAdvisorFakeModel(),
                executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(),
                engineer_prompt_profile=self._engineer_profile(),
                context_window=2048, defer_catalog=True,
                session_id=session_id)
            try:
                self.assertEqual(
                    reopened._goal["failure_classification"], "TOOL_FAILURE")
                self.assertEqual(reopened._goal_proposal["status"], "pending")
                self.assertEqual(
                    reopened._goal_proposal["proposal_id"],
                    proposal["proposal_id"])
                self.assertEqual(
                    reopened._goal_proposal["bundle_set_hash"], stored_hash)
                restored_set = reopened._proposal_bundle_set(
                    reopened._goal_proposal)
                self.assertEqual(restored_set.bundle_set_hash, stored_hash)
                restored_bundle = restored_set.bundles[0]
                self.assertEqual(
                    restored_bundle.intent_slice.parent_intent_hash,
                    bundle.intent_hash)
                self.assertEqual(restored_bundle.intent_slice.generation, 2)
                self.assertEqual(
                    restored_bundle.engineer_envelope.acceptance_rubric[0]
                    .rubric_id, "read")
                again = reopened.goal_action({"action": "replan"})
                self.assertFalse(again["ok"])
                self.assertEqual(
                    again["error_code"], "proposal_state_invalid")
                approved = reopened.goal_action({
                    "action": "approve_plan", **proposal})
                self.assertTrue(approved["ok"])
                self.assertEqual(
                    reopened._goal_proposal["status"], "approved")
                self.assertEqual(
                    reopened.goal_contract_bundle.intent_slice.generation, 2)
                self.assertEqual(
                    reopened.goal_contract_bundle.envelope_hash,
                    proposal["envelope_hash"])
            finally:
                reopened.close()

    def test_goal_replan_reuses_bounded_advisor_budget(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel()
            session, _bundle, _previous = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                missing_cap = session.goal_action({
                    "action": "replan",
                    "advisor_budget": {"max_tokens": 100},
                })
                self.assertFalse(missing_cap["ok"])
                self.assertEqual(
                    missing_cap["error_code"], "invalid_advisor_budget")
                result = session.goal_action({
                    "action": "replan",
                    "advisor_budget": {"max_attempts": 1},
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["plan"]["advisor_budget"], {
                    "max_attempts": 1,
                    "attempts_used": 1,
                    "tokens_used": 0,
                    "enforced": True,
                })
                self.assertEqual(
                    session._goal_proposal["advisor_budget"],
                    result["plan"]["advisor_budget"])
                self.assertEqual(adapter.calls, 1)
            finally:
                session.close()

    def test_goal_replan_carries_advisor_budget_across_generations(self):
        """A Goal-level advisor quota cannot reset at the next replan."""
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel()
            session, _bundle, _previous = self._bound_failed_goal_session(
                tmp, adapter)
            try:
                first = session.goal_action({
                    "action": "replan",
                    "advisor_budget": {"max_attempts": 2},
                })
                self.assertTrue(first["ok"])
                self.assertEqual(
                    first["plan"]["advisor_budget"]["attempts_used"], 1)
                approved = session.goal_action({
                    "action": "approve_plan", **first["proposal"]})
                self.assertTrue(approved["ok"])
                resumed = session.goal_action({
                    "action": "resume", "message": "continue"})
                self.assertTrue(resumed["ok"])
                _wait_idle(session)
                adapter.plan_generation = 3
                second = session.goal_action({
                    "action": "replan",
                    "advisor_budget": {"max_attempts": 2},
                })
                self.assertTrue(second["ok"])
                self.assertEqual(
                    second["plan"]["advisor_budget"]["max_attempts"], 2)
                self.assertEqual(
                    second["plan"]["advisor_budget"]["attempts_used"], 2)
                self.assertEqual(adapter.calls, 2)
            finally:
                session.close()

    def test_goal_replan_rejects_budget_reset_or_corrupt_prior_projection(self):
        prior = {
            "max_attempts": 2,
            "attempts_used": 1,
            "tokens_used": 0,
            "enforced": True,
        }
        with self.assertRaises(ValueError):
            ChatSession._goal_plan_budget(
                {"advisor_budget": {"max_attempts": 3}}, prior)
        with self.assertRaises(ValueError):
            ChatSession._goal_plan_budget(
                {"advisor_budget": {"max_attempts": 2, "max_tokens": 100}},
                prior)
        with self.assertRaises(ValueError):
            ChatSession._goal_plan_budget(
                {}, {"max_attempts": 2, "tokens_used": 0, "enforced": True})
        _limits, exhausted, _cap = ChatSession._goal_plan_budget(
            {}, {"max_attempts": 2, "attempts_used": 2,
                 "tokens_used": 0, "enforced": True})
        self.assertFalse(exhausted.reserve_attempt())

    def test_goal_replan_rejects_concurrent_request_before_second_model_call(self):
        class _BlockingReplanAdvisor(_ReplanAdvisorFakeModel):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def complete_with_context(self, messages, request_context):
                self.entered.set()
                if not self.release.wait(timeout=5):
                    raise AssertionError("concurrent replan test was not released")
                return super().complete_with_context(messages, request_context)

        with TemporaryDirectory() as tmp:
            adapter = _BlockingReplanAdvisor()
            session, _bundle, _previous = self._bound_failed_goal_session(
                tmp, adapter)
            first_result = {}
            thread = threading.Thread(
                target=lambda: first_result.update(
                    session.goal_action({"action": "replan"})),
                daemon=True,
            )
            try:
                thread.start()
                self.assertTrue(adapter.entered.wait(timeout=5))
                second = session.goal_action({"action": "replan"})
                self.assertFalse(second["ok"])
                self.assertEqual(
                    second["error_code"], "replan_in_progress")
                adapter.release.set()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
                self.assertTrue(first_result.get("ok"))
                self.assertEqual(adapter.calls, 1)
            finally:
                adapter.release.set()
                thread.join(timeout=5)
                session.close()

    def test_goal_replan_http_route_returns_needs_review_and_publishes_event(self):
        with TemporaryDirectory() as tmp:
            adapter = _ReplanAdvisorFakeModel()
            session, _bundle, _previous = self._bound_failed_goal_session(
                tmp, adapter)
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(
                target=server.serve_forever,
                name="web-goal-replan-http-contract",
                daemon=True,
            )
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, result = _post(
                    base, "/api/goal", {"action": "replan"})
                self.assertEqual(status, 200)
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "needs_review")
                self.assertFalse(result["execution_started"])
                self.assertEqual(result["proposal"]["status"], "pending")
                events = [
                    item for item in session.hub.snapshot()
                    if item.get("kind") == "goal_plan_proposed"
                ]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["status"], "needs_review")
                self.assertEqual(
                    events[0]["replan"]["failure_classification"],
                    "TOOL_FAILURE",
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                session.close()

    def test_goal_plan_persists_attempts_only_advisor_budget(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile())
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                    "advisor_budget": {"max_attempts": 1},
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["proposal"]["status"], "pending")
                self.assertEqual(
                    session._load_goal_proposal()["advisor_budget"], {
                        "max_attempts": 1, "attempts_used": 1,
                        "tokens_used": 0, "enforced": True,
                    })
            finally:
                session.close()

    def test_goal_plan_retries_incomplete_once_with_bounded_budget(self):
        with TemporaryDirectory() as tmp:
            adapter = _RetryAdvisorFakeModel("incomplete")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                })
                self.assertTrue(result["ok"])
                self.assertEqual(adapter.plan_calls, 2)
                self.assertEqual(
                    result["plan"]["retry"]["retry_max_output_tokens"], 1024)
                self.assertTrue(any(
                    event.get("kind") == "goal_plan_proposed"
                    and event.get("plan_retry", {}).get("attempted") is True
                    for event in session.hub.snapshot()
                ))
            finally:
                session.close()

    def test_goal_plan_advisor_max_attempts_is_shared_by_retry(self):
        with TemporaryDirectory() as tmp:
            adapter = _RetryAdvisorFakeModel("incomplete")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-budget-attempts",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                    "advisor_budget": {"max_attempts": 1},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(adapter.plan_calls, 1)
                self.assertEqual(result["plan"]["classification"],
                                 "BUDGET_EXCEEDED")
                self.assertEqual(result["plan"]["advisor_budget"], {
                    "max_attempts": 1, "attempts_used": 1,
                    "tokens_used": 0, "enforced": True,
                })
            finally:
                session.close()

    def test_goal_plan_advisor_token_budget_rejects_before_provider_call(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-budget-tokens",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                    "advisor_budget": {"max_tokens": 15},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(adapter.calls, 0)
                self.assertEqual(result["plan"]["classification"],
                                 "BUDGET_EXCEEDED")
            finally:
                session.close()

    def test_goal_plan_advisor_token_budget_requires_output_cap(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-budget-invalid",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "advisor_budget": {"max_tokens": 100},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "invalid_advisor_budget")
                self.assertEqual(adapter.calls, 0)
            finally:
                session.close()

    def test_goal_plan_actual_usage_over_budget_blocks_without_retry(self):
        with TemporaryDirectory() as tmp:
            adapter = _OverBudgetAdvisorFakeModel()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-budget-overrun",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                    "advisor_budget": {"max_tokens": 150, "max_attempts": 2},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["plan"]["classification"],
                                 "BUDGET_EXCEEDED")
                self.assertIsNone(session._goal_proposal)
                self.assertNotIn("retry", result["plan"])
            finally:
                session.close()

    def test_goal_plan_persists_advisor_budget_and_reloads_it(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            adapter = _AdvisorFakeModel()
            session = ChatSession(
                workspace, adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            request = {
                "action": "plan", "goal_id": "goal-plan",
                "parent_intent_hash": "a" * 64, "generation": 1,
                "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                "authorized_tools": ["read_file"],
                "authorized_paths": ["workspace/a.txt"],
                "prohibitions": ["不得读取其他路径"],
                "report_schema": "oi.engineer.report.v1",
                "max_output_tokens": 512,
                "advisor_budget": {"max_tokens": 5000, "max_attempts": 2},
            }
            try:
                result = session.goal_action(request)
                self.assertTrue(result["ok"])
                expected = result["plan"]["advisor_budget"]
                persisted = json.loads(
                    (workspace / "journal" / "goal.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(
                    persisted["proposal"]["advisor_budget"], expected)
                self.assertNotIn("secret_response", persisted["proposal"])
            finally:
                session.close()
            reopened = ChatSession(
                workspace, adapter=_AdvisorFakeModel(), executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                self.assertEqual(
                    reopened._goal_proposal["advisor_budget"], expected)
                self.assertEqual(
                    reopened._proposal_metadata(reopened._goal_proposal)[
                        "advisor_budget"], expected)
            finally:
                reopened.close()

    def test_goal_plan_loads_legacy_proposal_without_advisor_budget(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            adapter = _AdvisorFakeModel()
            session = ChatSession(
                workspace, adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                })
                self.assertTrue(result["ok"])
                goal_path = workspace / "journal" / "goal.json"
                payload = json.loads(goal_path.read_text(encoding="utf-8"))
                payload["proposal"].pop("advisor_budget", None)
                goal_path.write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            finally:
                session.close()
            reopened = ChatSession(
                workspace, adapter=_AdvisorFakeModel(), executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                self.assertIsNotNone(reopened._goal_proposal)
                self.assertNotIn("advisor_budget", reopened._goal_proposal)
            finally:
                reopened.close()

    def test_goal_plan_retry_keeps_initial_and_retry_within_total_budget(self):
        with TemporaryDirectory() as tmp:
            adapter = _RetryAdvisorFakeModel("incomplete")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 1024,
                })
                self.assertTrue(result["ok"])
                self.assertEqual(adapter.plan_calls, 2)
                retry = result["plan"]["retry"]
                self.assertEqual(retry["retry_max_output_tokens"], 1024)
                self.assertLessEqual(
                    retry["initial_max_output_tokens"]
                    + retry["retry_max_output_tokens"], 2048)
            finally:
                session.close()

    def test_goal_plan_retries_structural_validation_once(self):
        with TemporaryDirectory() as tmp:
            adapter = _RetryAdvisorFakeModel("invalid")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                })
                self.assertTrue(result["ok"])
                self.assertEqual(adapter.plan_calls, 2)
                self.assertEqual(
                    result["plan"]["retry"]["reason"],
                    "FORMAT_ERROR")
                self.assertEqual(
                    result["plan"]["retry"]["initial_reason"],
                    "advisor_response_invalid_json")
                self.assertEqual(
                    result["plan"]["retry"]["retry_max_output_tokens"],
                    1024)
                retry = result["plan"]["retry"]
                self.assertTrue(retry["usage_complete"])
                self.assertEqual(retry["initial_input_tokens"], 10)
                self.assertEqual(retry["initial_output_tokens"], 8)
                self.assertEqual(retry["retry_input_tokens"], 10)
                self.assertEqual(retry["retry_output_tokens"], 20)
                self.assertEqual(retry["cumulative_total_tokens"], 48)
                self.assertTrue(retry["duration_complete"])
                self.assertGreaterEqual(retry["initial_duration_seconds"], 0)
                self.assertGreaterEqual(retry["retry_duration_seconds"], 0)
                self.assertEqual(
                    retry["cumulative_duration_seconds"],
                    round(retry["initial_duration_seconds"]
                          + retry["retry_duration_seconds"], 3))
            finally:
                session.close()

    def test_goal_plan_does_not_retry_authority_or_binding_violation(self):
        for first_kind, reason in (
                ("unauthorized_tool", "advisor_plan_authority_violation"),
                ("wrong_goal", "advisor_plan_binding_mismatch")):
            with self.subTest(first_kind=first_kind):
                with TemporaryDirectory() as tmp:
                    adapter = _RetryAdvisorFakeModel(first_kind)
                    session = ChatSession(
                        Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                        prompt_profile=self._advisor_profile(adapter.model),
                        engineer_prompt_profile=self._engineer_profile(),
                    )
                    try:
                        result = session.goal_action({
                            "action": "plan", "goal_id": "goal-plan",
                            "parent_intent_hash": "a" * 64, "generation": 1,
                            "objective": "拆分授权文件闭环",
                            "acceptance": "得到计划",
                            "authorized_tools": ["read_file"],
                            "authorized_paths": ["workspace/a.txt"],
                            "prohibitions": ["不得读取其他路径"],
                            "report_schema": "oi.engineer.report.v1",
                            "max_output_tokens": 512,
                        })
                        self.assertFalse(result["ok"])
                        self.assertEqual(adapter.plan_calls, 1)
                        self.assertEqual(
                            result["plan"]["classification"],
                            "ADVISOR_PLAN_INVALID")
                        self.assertEqual(result["plan"]["reason"], reason)
                        self.assertNotIn("retry", result["plan"])
                    finally:
                        session.close()

    def test_goal_plan_does_not_retry_refusal_or_provider_filter(self):
        for first_kind, classification in (
                ("refusal", "MODEL_REFUSAL"),
                ("filter", "PROVIDER_CONTENT_FILTER")):
            with self.subTest(first_kind=first_kind):
                with TemporaryDirectory() as tmp:
                    adapter = _RetryAdvisorFakeModel(first_kind)
                    session = ChatSession(
                        Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                        prompt_profile=self._advisor_profile(adapter.model),
                        engineer_prompt_profile=self._engineer_profile(),
                    )
                    try:
                        result = session.goal_action({
                            "action": "plan", "goal_id": "goal-no-retry",
                            "parent_intent_hash": "a" * 64, "generation": 1,
                            "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                            "authorized_tools": ["read_file"],
                            "authorized_paths": ["workspace/a.txt"],
                            "prohibitions": ["不得读取其他路径"],
                            "report_schema": "oi.engineer.report.v1",
                            "max_output_tokens": 512,
                        })
                        self.assertFalse(result["ok"])
                        self.assertEqual(adapter.plan_calls, 1)
                        self.assertEqual(
                            result["plan"]["classification"], classification)
                        self.assertNotIn("retry", result["plan"])
                    finally:
                        session.close()

    def test_goal_plan_does_not_retry_without_budget_or_on_transport_error(self):
        for first_kind, budget in (("incomplete", None), ("transport", 512)):
            with self.subTest(first_kind=first_kind, budget=budget):
                with TemporaryDirectory() as tmp:
                    adapter = _RetryAdvisorFakeModel(first_kind)
                    session = ChatSession(
                        Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                        prompt_profile=self._advisor_profile(adapter.model),
                        engineer_prompt_profile=self._engineer_profile(),
                    )
                    try:
                        payload = {
                            "action": "plan", "goal_id": "goal-no-retry-boundary",
                            "parent_intent_hash": "a" * 64, "generation": 1,
                            "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                            "authorized_tools": ["read_file"],
                            "authorized_paths": ["workspace/a.txt"],
                            "prohibitions": ["不得读取其他路径"],
                            "report_schema": "oi.engineer.report.v1",
                        }
                        if budget is not None:
                            payload["max_output_tokens"] = budget
                        result = session.goal_action(payload)
                        self.assertFalse(result["ok"])
                        self.assertEqual(adapter.plan_calls, 1)
                        self.assertNotIn("retry", result["plan"])
                    finally:
                        session.close()

    def test_goal_plan_retry_usage_is_incomplete_when_provider_omits_usage(self):
        with TemporaryDirectory() as tmp:
            adapter = _RetryAdvisorFakeModel("invalid_missing")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan-missing-usage",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 512,
                })
                self.assertFalse(result["ok"])
                self.assertEqual(adapter.plan_calls, 2)
                retry = result["plan"]["retry"]
                self.assertEqual(
                    retry["initial_reason"],
                    "advisor_plan_schema_invalid")
                self.assertFalse(retry["usage_complete"])
                self.assertIsNone(retry["cumulative_input_tokens"])
                self.assertIsNone(retry["cumulative_output_tokens"])
                self.assertIsNone(retry["cumulative_total_tokens"])
            finally:
                session.close()

    def test_goal_plan_accepted_binds_advisor_handoff_and_safe_sse_projection(self):
        with TemporaryDirectory() as tmp:
            adapter = OpenAIChatAdapter(
                base_url="https://openai.example/v1",
                model="deepseek-v4.1-flash-1214",
                api_key="",
                stream=False,
            )
            response = _AdvisorFakeModel().complete_with_context([], None)
            adapter.complete_with_context = lambda messages, request_context: response
            advisor = self._advisor_profile(adapter.model)
            engineer = self._engineer_profile()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=advisor, engineer_prompt_profile=engineer,
                context_window=2048, defer_catalog=True,
            )
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            cursor = session.hub.cursor()
            try:
                status, planned = _post(base, "/api/goal", {
                    "action": "plan",
                    "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64,
                    "generation": 1,
                    "objective": "拆分一个授权文件闭环",
                    "acceptance": "得到受限工程师计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertEqual(status, 200)
                self.assertTrue(planned["ok"])
                proposal = planned["proposal"]
                persisted_bundle = session._goal_proposal["bundles"][0]
                handoff = persisted_bundle["context_handoff"]
                response_digest = hashlib.sha256(
                    response.text.encode("utf-8")).hexdigest()
                self.assertIsInstance(handoff, dict)
                self.assertEqual(handoff["handoff_id"], proposal["handoff_id"])
                self.assertEqual(
                    handoff["source_provider"], str(session._bound_provider.id))
                self.assertEqual(
                    handoff["target_provider"], str(session._bound_provider.id))
                self.assertEqual(handoff["source_model_id"], adapter.model)
                self.assertEqual(handoff["target_model_id"], engineer.model_id)
                self.assertEqual(
                    handoff["source_generation"],
                    persisted_bundle["intent_slice"]["generation"],
                )
                self.assertEqual(
                    handoff["sparse_intent_hash"],
                    persisted_bundle["intent_slice"]["intent_hash"],
                )
                manifest = handoff["context_digest_text"]
                self.assertTrue(manifest)
                self.assertLess(len(manifest.encode("utf-8")), 4096)
                self.assertTrue(manifest.startswith(
                    "[ADVISOR ENGINEER HANDOFF] "))
                manifest_payload = json.loads(manifest.split("] ", 1)[1])
                self.assertTrue({
                    "intent_hash", "envelope_hash", "generation", "step_id",
                    "response_sha256",
                }.issubset(manifest_payload))
                self.assertEqual(
                    manifest_payload["intent_hash"],
                    persisted_bundle["intent_slice"]["intent_hash"],
                )
                self.assertEqual(
                    manifest_payload["envelope_hash"],
                    persisted_bundle["engineer_envelope"]["envelope_hash"],
                )
                self.assertEqual(
                    manifest_payload["generation"],
                    persisted_bundle["intent_slice"]["generation"],
                )
                self.assertEqual(
                    manifest_payload["step_id"],
                    persisted_bundle["intent_slice"]["step_id"],
                )
                self.assertEqual(manifest_payload["response_sha256"], response_digest)
                self.assertEqual(
                    handoff["context_digest_sha256"],
                    hashlib.sha256(manifest.encode("utf-8")).hexdigest(),
                )
                self.assertEqual(handoff["uncached_input_tokens"], response.input_tokens)
                self.assertEqual(handoff["context_window_tokens"], 2048)
                self.assertGreater(handoff["observed_ratio"], 0)
                self.assertLessEqual(handoff["observed_ratio"], 1)
                self.assertGreater(handoff["threshold_ratio"], 0)
                self.assertLessEqual(handoff["threshold_ratio"], 1)
                self.assertEqual(
                    handoff["threshold_ratio"],
                    min(0.8, handoff["observed_ratio"]),
                )
                self.assertGreaterEqual(
                    handoff["observed_ratio"], handoff["threshold_ratio"])
                self.assertEqual(handoff["handoff_mode"], "sparse_projection")
                self.assertEqual(handoff["cache_handle"], "")
                self.assertEqual(handoff["reason"],
                                 "advisor plan accepted engineer handoff")
                self.assertEqual(
                    planned["plan"]["bundles"][0]["handoff"]["handoff_mode"],
                    "sparse_projection",
                )
                raw_response = response.text
                self.assertNotIn(raw_response, json.dumps(planned, ensure_ascii=False))

                sse_response = urllib.request.urlopen(
                    base + "/api/goal/events?cursor="
                    + urllib.parse.quote(cursor), timeout=5)
                try:
                    sse_event = _read_sse_event(sse_response)
                finally:
                    sse_response.close()
                self.assertEqual(sse_event["kind"], "goal_plan_proposed")
                self.assertNotIn(raw_response,
                                 json.dumps(sse_event, ensure_ascii=False))

                approved = session.goal_action({
                    "action": "approve_plan", **proposal,
                })
                self.assertTrue(approved["ok"])
                self.assertEqual(session.goal_contract_bundle.handoff_id,
                                 handoff["handoff_id"])
            finally:
                server.shutdown()
                server.server_close()
                session.close()

            reopened = ChatSession(
                Path(tmp), adapter=OpenAIChatAdapter(
                    base_url="https://openai.example/v1",
                    model="deepseek-v4.1-flash-1214", api_key="", stream=False),
                executor=_FakeExecutor(), prompt_profile=advisor,
                engineer_prompt_profile=engineer, context_window=2048,
                defer_catalog=True,
            )
            try:
                self.assertEqual(reopened._goal_proposal["status"], "approved")
                self.assertEqual(reopened.goal_contract_bundle.handoff_id,
                                 handoff["handoff_id"])
                self.assertEqual(
                    reopened.goal_contract_bundle_set.bundles[0].handoff_id,
                    handoff["handoff_id"],
                )
                with patch.object(reopened, "_start_durable_goal",
                                  return_value=(True, "")):
                    started = reopened.goal_action({
                        "action": "start",
                        "proposal_id": proposal["proposal_id"],
                    })
                self.assertTrue(started["ok"])
                self.assertEqual(started["goal"]["handoff_id"], handoff["handoff_id"])
            finally:
                reopened.close()

    def test_goal_plan_openai_handoff_failure_blocks_without_proposal(self):
        with TemporaryDirectory() as tmp:
            adapter = OpenAIChatAdapter(
                base_url="https://openai.example/v1",
                model="deepseek-v4.1-flash-1214",
                api_key="",
                stream=False,
            )
            accepted = _AdvisorFakeModel().complete_with_context([], None)
            response = ModelResponse(
                text=accepted.text,
                finish_reason=accepted.finish_reason,
                input_tokens=None,
                output_tokens=accepted.output_tokens,
            )
            adapter.complete_with_context = lambda messages, request_context: response
            advisor = self._advisor_profile(adapter.model)
            engineer = self._engineer_profile()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=advisor, engineer_prompt_profile=engineer,
                context_window=2048, defer_catalog=True,
            )
            try:
                result = session.goal_action({
                    "action": "plan",
                    "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64,
                    "generation": 1,
                    "objective": "拆分一个授权文件闭环",
                    "acceptance": "得到受限工程师计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "handoff_unavailable")
                self.assertNotIn("proposal", result)
                self.assertIsNone(session._goal_proposal)
            finally:
                session.close()

    def test_goal_plan_retries_incomplete_reasoning_with_remaining_advisor_budget(self):
        with TemporaryDirectory() as tmp:
            adapter = _RetryAdvisorFakeModel("incomplete")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan-budget-retry",
                    "parent_intent_hash": "b" * 64, "generation": 1,
                    "objective": "拆分授权文件闭环", "acceptance": "得到计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "max_output_tokens": 4096,
                    "advisor_budget": {"max_attempts": 2},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(adapter.plan_calls, 2)
                self.assertTrue(result["plan"]["retry"]["attempted"])
                self.assertEqual(
                    result["plan"]["retry"]["retry_max_output_tokens"], 4096)
            finally:
                session.close()

    def test_goal_plan_incomplete_reasoning_exposes_safe_route_without_engineer(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            profile = self._advisor_profile(adapter.model)
            engineer_profile = self._engineer_profile()
            session = ChatSession(Path(tmp), adapter=adapter,
                                  executor=_FakeExecutor(),
                                  prompt_profile=profile,
                                  engineer_prompt_profile=engineer_profile)
            try:
                with patch.object(
                        adapter, "complete_with_context",
                        return_value=ModelResponse(
                            text="raw model text", finish_reason="length")):
                    result = session.goal_action({
                        "action": "plan",
                        "goal_id": "goal-plan-incomplete",
                        "parent_intent_hash": "b" * 64,
                        "generation": 1,
                        "objective": "拆分一个授权文件闭环",
                        "acceptance": "得到受限工程师计划",
                        "authorized_tools": ["read_file"],
                        "authorized_paths": ["workspace/a.txt"],
                        "prohibitions": ["不得读取其他路径"],
                        "report_schema": "oi.engineer.report.v1",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["plan"]["classification"],
                                 "INCOMPLETE_REASONING")
                self.assertEqual(result["plan"]["reason"], "plan_incomplete")
                self.assertEqual(result["phase"], "incomplete")
                self.assertEqual(result["next_action"], "review_or_retry")
                self.assertEqual(result["route_action"], "review_or_retry")
                self.assertNotIn("proposal", result)
                self.assertIsNone(session._goal_proposal)
                self.assertFalse(any(
                    item["kind"] == "engineer_batch_started"
                    for item in session.hub.snapshot()))
                event = next(
                    item for item in session.hub.snapshot()
                    if item["kind"] == "goal_plan_proposed")
                self.assertEqual(event["phase"], "incomplete")
                self.assertEqual(event["next_action"], "review_or_retry")
                self.assertEqual(event["route_action"], "review_or_retry")
                self.assertEqual(event["reason"], "plan_incomplete")
                self.assertEqual(event["handoff_modes"], [])
                self.assertNotIn("raw model text",
                                 json.dumps(result, ensure_ascii=False))
                self.assertNotIn("raw model text",
                                 json.dumps(event, ensure_ascii=False))
            finally:
                session.close()

    def test_goal_plan_missing_authorization_pauses_for_scope_without_engineer(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=self._advisor_profile(adapter.model),
                engineer_prompt_profile=self._engineer_profile(),
            )
            try:
                result = session.goal_action({
                    "action": "plan",
                    "goal_id": "goal-plan-auth",
                    "parent_intent_hash": "c" * 64,
                    "generation": 1,
                    "objective": "拆分一个工程闭环",
                    "acceptance": "得到受限工程师计划",
                    "authorized_tools": [],
                    "authorized_paths": [],
                    "prohibitions": [],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["plan"]["classification"],
                                 "MISSING_AUTHORIZATION")
                self.assertEqual(result["phase"], "authorization")
                self.assertEqual(result["next_action"],
                                 "request_authorization")
                self.assertNotIn("proposal", result)
                self.assertFalse(any(
                    item["kind"] == "engineer_batch_started"
                    for item in session.hub.snapshot()))
            finally:
                session.close()

    def test_goal_plan_requires_a_distinct_engineer_profile(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            advisor = get_builtin_prompt_profile("model_prompt.deepseek.structured")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=advisor,
            )
            request = {
                "action": "plan", "goal_id": "goal-plan",
                "parent_intent_hash": "a" * 64, "generation": 1,
                "objective": "拆分一个授权文件闭环", "acceptance": "得到受限工程师计划",
                "authorized_tools": ["read_file"],
                "authorized_paths": ["workspace/a.txt"],
                "prohibitions": ["不得读取其他路径"],
                "report_schema": "oi.engineer.report.v1",
            }
            try:
                missing = session.goal_action(request)
                self.assertFalse(missing["ok"])
                self.assertEqual(missing["error_code"],
                                 "engineer_prompt_profile_required")
                wrong = dict(request, engineer_prompt_profile=advisor.to_dict())
                invalid = session.goal_action(wrong)
                self.assertFalse(invalid["ok"])
                self.assertEqual(invalid["error_code"],
                                 "invalid_engineer_prompt_profile")
            finally:
                session.close()

    def test_goal_plan_approve_start_uses_payload_engineer_profile_and_envelope_task_id(self):
        with TemporaryDirectory() as tmp:
            adapter = OpenAIChatAdapter(
                base_url="https://offline.invalid/v1",
                model="deepseek-v4.1-flash-1214",
                api_key="",
                stream=False,
            )
            plan_response = json.dumps({
                "schema_version": 1,
                "goal_id": "goal-plan",
                "generation": 1,
                "steps": [{
                    "task_id": "planner-task-1",
                    "step_id": "step-1",
                    "objective": "读取授权文件",
                    "authorization_scope": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "acceptance": "返回文件内容",
                    "tool_allowlist": ["read_file"],
                    "path_allowlist": ["workspace/a.txt"],
                    "acceptance_rubric": [{
                        "rubric_id": "read",
                        "pass_condition": "工具成功返回内容",
                        "required_evidence": ["tool_success"],
                        "rubric_version": 1,
                    }],
                    "required_evidence": ["tool_success"],
                    "report_schema": "oi.engineer.report.v1",
                }],
            }, ensure_ascii=False)
            adapter.complete_with_context = lambda messages, context: ModelResponse(
                text=plan_response, input_tokens=10, finish_reason="stop")
            advisor = get_builtin_prompt_profile("model_prompt.deepseek.structured")
            engineer = get_builtin_prompt_profile(
                "model_prompt.astra.authorization_first")
            session_default_engineer = get_builtin_prompt_profile(
                "model_prompt.fable.privacy_first")
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=advisor,
                engineer_prompt_profile=session_default_engineer,
                defer_catalog=True,
            )
            self.assertTrue(callable(session.prompt_profile_resolver))
            self.assertFalse(hasattr(session, "resolver"))
            captured: dict[str, object] = {}

            class _Runtime:
                run_id = "offline-runtime"

                def run(self):
                    return RunResult(
                        status=RunStatus.COMPLETED, messages=[], turns=1,
                        tool_calls=(), tool_results=(),
                    )

            def runtime_factory(messages, **kwargs):
                captured["messages"] = messages
                captured["kwargs"] = kwargs
                return _Runtime()

            try:
                proposed = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "读取授权文件", "acceptance": "返回文件内容",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                    "engineer_prompt_profile": engineer.to_dict(),
                })
                self.assertTrue(proposed["ok"])
                self.assertEqual(
                    proposed["proposal"]["task_id"], "planner-task-1")
                self.assertEqual(
                    session._goal_proposal["bundles"][0]["engineer_envelope"]
                    ["prompt_profile"]["prompt_id"], engineer.prompt_id)
                approved = session.goal_action({
                    "action": "approve_plan", **proposed["proposal"],
                })
                self.assertTrue(approved["ok"])
                with patch.object(session, "_runtime", side_effect=runtime_factory):
                    started = session.goal_action({
                        "action": "start", "proposal_id": proposed["proposal"]["proposal_id"],
                        "objective": "读取授权文件",
                        "acceptance": "返回文件内容",
                    })
                    self.assertTrue(started["ok"])
                    _wait_idle(session)
                execution = session.goal_snapshot()["goal"]["execution"]
                self.assertEqual(execution["prompt_profile"], advisor.to_dict())
                self.assertEqual(execution["model"], advisor.model_id)
                self.assertEqual(
                    execution["engineer_prompt_profile"], engineer.to_dict())
                self.assertEqual(execution["engineer_model"], engineer.model_id)
                self.assertEqual(session._goal_adapter.task_id, "planner-task-1")
                runtime_messages = captured["messages"]
                self.assertIsInstance(runtime_messages, list)
                template = get_builtin_prompt_profile_registry().resolve(engineer)
                self.assertTrue(runtime_messages[0]["content"].startswith(template + "\n"))
                self.assertIn("工程师当前闭环，仅执行授权切片，不扩展目标。",
                              runtime_messages[0]["content"])
                self.assertEqual(captured["kwargs"]["adapter"].model,
                                 engineer.model_id)
            finally:
                session.close()

    def test_goal_plan_approval_persists_full_bundle_and_reopens_bound(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            profile = self._advisor_profile(adapter.model)
            engineer_profile = self._engineer_profile()
            session = ChatSession(Path(tmp), adapter=adapter,
                                  executor=_FakeExecutor(),
                                  prompt_profile=profile,
                                  engineer_prompt_profile=engineer_profile)
            try:
                proposed = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分一个授权文件闭环",
                    "acceptance": "得到受限工程师计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertTrue(proposed["ok"])
                proposal = proposed["proposal"]
                self.assertEqual(proposal["status"], "pending")
                self.assertEqual(len(proposal["bundle_set_hash"]), 64)
                persisted = json.loads(
                    (Path(tmp) / "journal" / "goal.json").read_text(encoding="utf-8"))
                self.assertEqual(persisted["proposal"]["status"], "pending")
                self.assertEqual(
                    persisted["proposal"]["bundle_set_hash"],
                    proposal["bundle_set_hash"],
                )
                self.assertIn("engineer_envelope", persisted["proposal"]["bundles"][0])
                profile_payload = persisted["proposal"]["bundles"][0][
                    "engineer_envelope"]["prompt_profile"]
                self.assertEqual(profile_payload["model_id"], engineer_profile.model_id)
                self.assertNotEqual(profile_payload["prompt_id"], profile.prompt_id)

                missing = session.goal_action({
                    "action": "start", "proposal_id": proposal["proposal_id"],
                    "objective": "拆分一个授权文件闭环", "acceptance": "得到受限工程师计划",
                })
                self.assertFalse(missing["ok"])
                self.assertEqual(missing["error_code"], "proposal_required")

                approved = session.goal_action({
                    "action": "approve_plan", **proposal,
                })
                self.assertTrue(approved["ok"])
                self.assertEqual(approved["approval_status"], "approved")
                self.assertFalse(approved["execution_started"])
                self.assertIsNotNone(session.goal_contract_bundle)
                self.assertIsNotNone(session.goal_contract_bundle_set)
                self.assertEqual(len(session.goal_contract_bundle_set.bundles), 1)
                self.assertEqual(session._goal_proposal["status"], "approved")
            finally:
                session.close()

            legacy_path = Path(tmp) / "journal" / "goal.json"
            legacy_payload = json.loads(legacy_path.read_text(encoding="utf-8"))
            legacy_payload["proposal"].pop("bundle_set_hash", None)
            legacy_path.write_text(
                json.dumps(legacy_payload), encoding="utf-8",
            )
            reopened = ChatSession(Path(tmp), adapter=_AdvisorFakeModel(),
                                   executor=_FakeExecutor(),
                                   prompt_profile=profile,
                                   engineer_prompt_profile=engineer_profile)
            try:
                self.assertIsNotNone(reopened.goal_contract_bundle)
                self.assertIsNotNone(reopened.goal_contract_bundle_set)
                self.assertEqual(reopened._goal_proposal["status"], "approved")
                self.assertEqual(
                    reopened._goal_proposal["bundle_set_hash"],
                    proposal["bundle_set_hash"],
                )
                with patch.object(reopened, "_start_durable_goal",
                                  return_value=(True, "")) as start:
                    started = reopened.goal_action({
                        "action": "start", "proposal_id": proposal["proposal_id"],
                        "objective": "读取授权文件", "acceptance": "返回文件内容",
                    })
                self.assertTrue(started["ok"])
                start.assert_called_once()
            finally:
                reopened.close()

    def test_goal_start_reuses_persisted_approved_bundle_intent_defaults_after_restart(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            profile = self._advisor_profile(adapter.model)
            engineer_profile = self._engineer_profile()
            session = ChatSession(Path(tmp), adapter=adapter,
                                  executor=_FakeExecutor(),
                                  prompt_profile=profile,
                                  engineer_prompt_profile=engineer_profile)
            try:
                proposed = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分一个授权文件闭环",
                    "acceptance": "得到受限工程师计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertTrue(proposed["ok"])
                proposal = proposed["proposal"]
                approved = session.goal_action({
                    "action": "approve_plan", **proposal,
                })
                self.assertTrue(approved["ok"])
            finally:
                session.close()

            reopened = ChatSession(Path(tmp), adapter=_AdvisorFakeModel(),
                                   executor=_FakeExecutor(),
                                   prompt_profile=profile,
                                   engineer_prompt_profile=engineer_profile)
            try:
                self.assertEqual(reopened._goal_proposal["status"], "approved")
                self.assertIsNotNone(reopened.goal_contract_bundle)
                intent = reopened.goal_contract_bundle.intent_slice
                captured: dict[str, str] = {}

                def start(prompt: str, **kwargs):
                    captured["prompt"] = prompt
                    return True, ""

                with patch.object(reopened, "_start_durable_goal",
                                  side_effect=start) as start_durable:
                    started = reopened.goal_action({
                        "action": "start",
                        "proposal_id": proposal["proposal_id"],
                    })
                self.assertTrue(started["ok"])
                start_durable.assert_called_once()
                self.assertEqual(captured["prompt"], intent.objective)
                snapshot = reopened.goal_snapshot()["goal"]
                self.assertEqual(snapshot["objective"], intent.objective)
                self.assertEqual(snapshot["acceptance"], intent.acceptance)
            finally:
                reopened.close()

    def test_goal_plan_approve_start_and_get_persisted_intent_over_http(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            profile = self._advisor_profile(adapter.model)
            engineer_profile = self._engineer_profile()
            session = ChatSession(
                Path(tmp), adapter=adapter, executor=_FakeExecutor(),
                prompt_profile=profile,
                engineer_prompt_profile=engineer_profile,
            )
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, planned = _post(base, "/api/goal", {
                    "action": "plan",
                    "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64,
                    "generation": 1,
                    "objective": "拆分一个授权文件闭环",
                    "acceptance": "得到受限工程师计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                self.assertEqual(status, 200)
                self.assertTrue(planned["ok"])
                proposal = planned["proposal"]

                status, approved = _post(base, "/api/goal", {
                    "action": "approve_plan", **proposal,
                })
                self.assertEqual(status, 200)
                self.assertTrue(approved["ok"])
                self.assertEqual(approved["approval_status"], "approved")

                start_payload = {
                    "action": "start",
                    "proposal_id": proposal["proposal_id"],
                    "prompt": "拆分一个授权文件闭环",
                    "budget": {"max_tokens": 64},
                }
                self.assertEqual(
                    set(start_payload), {"action", "proposal_id", "prompt", "budget"})
                with patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")):
                    status, started = _post(base, "/api/goal", start_payload)
                self.assertEqual(status, 202)
                self.assertTrue(started["ok"])
                _wait_idle(session)

                with urllib.request.urlopen(base + "/api/goal", timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    snapshot = json.loads(response.read().decode("utf-8"))
                persisted = json.loads(
                    (session.journal_dir / "goal.json").read_text(encoding="utf-8"))
                intent = persisted["proposal"]["bundles"][0]["intent_slice"]
                goal = snapshot["goal"]
                self.assertEqual(goal["objective"], intent["objective"])
                self.assertEqual(goal["acceptance"], intent["acceptance"])
                self.assertNotEqual(
                    goal.get("reason"),
                    "goal contract bundle objective or acceptance mismatch",
                )
                self.assertEqual(
                    goal["objective"], session.goal_contract_bundle.intent_slice.objective)
                self.assertEqual(
                    goal["acceptance"], session.goal_contract_bundle.intent_slice.acceptance)
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_goal_plan_approval_rejects_hash_mismatch_and_corrupt_proposal(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            profile = self._advisor_profile(adapter.model)
            engineer_profile = self._engineer_profile()
            session = ChatSession(Path(tmp), adapter=adapter,
                                  executor=_FakeExecutor(), prompt_profile=profile,
                                  engineer_prompt_profile=engineer_profile)
            try:
                proposed = session.goal_action({
                    "action": "plan", "goal_id": "goal-plan",
                    "parent_intent_hash": "a" * 64, "generation": 1,
                    "objective": "拆分一个授权文件闭环", "acceptance": "得到受限工程师计划",
                    "authorized_tools": ["read_file"],
                    "authorized_paths": ["workspace/a.txt"],
                    "prohibitions": ["不得读取其他路径"],
                    "report_schema": "oi.engineer.report.v1",
                })
                proposal = proposed["proposal"]
                bad = dict(proposal, envelope_hash="f" * 64)
                rejected = session.goal_action({"action": "approve_plan", **bad})
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"], "proposal_binding_mismatch")
                bad_set = dict(proposal, bundle_set_hash="0" * 64)
                rejected_set = session.goal_action({"action": "approve_plan", **bad_set})
                self.assertFalse(rejected_set["ok"])
                self.assertEqual(rejected_set["error_code"], "proposal_binding_mismatch")
            finally:
                session.close()

            goal_path = Path(tmp) / "journal" / "goal.json"
            goal_path.write_text(json.dumps({
                "schema": 1, "session_id": "web-chat", "proposal": {"broken": True},
            }), encoding="utf-8")
            reopened = ChatSession(Path(tmp), adapter=_AdvisorFakeModel(),
                                   executor=_FakeExecutor(), prompt_profile=profile,
                                   engineer_prompt_profile=engineer_profile)
            try:
                unavailable = reopened.goal_action({
                    "action": "approve_plan", "proposal_id": "x",
                })
                self.assertFalse(unavailable["ok"])
                self.assertEqual(unavailable["error_code"], "proposal_unavailable")
            finally:
                reopened.close()

    def test_goal_proposal_write_failure_never_reports_success(self):
        with TemporaryDirectory() as tmp:
            adapter = _AdvisorFakeModel()
            profile = self._advisor_profile(adapter.model)
            engineer_profile = self._engineer_profile()
            session = ChatSession(Path(tmp), adapter=adapter,
                                  executor=_FakeExecutor(), prompt_profile=profile,
                                  engineer_prompt_profile=engineer_profile)
            request = {
                "action": "plan", "goal_id": "goal-plan",
                "parent_intent_hash": "a" * 64, "generation": 1,
                "objective": "拆分一个授权文件闭环", "acceptance": "得到受限工程师计划",
                "authorized_tools": ["read_file"],
                "authorized_paths": ["workspace/a.txt"],
                "prohibitions": ["不得读取其他路径"],
                "report_schema": "oi.engineer.report.v1",
            }
            try:
                with patch("harness.tools.web_chat.server.atomic_json",
                           side_effect=OSError("disk full")):
                    failed = session.goal_action(request)
                self.assertFalse(failed["ok"])
                self.assertEqual(failed["error_code"], "proposal_unavailable")
                self.assertIsNone(session._goal_proposal)
            finally:
                session.close()

            session = ChatSession(Path(tmp), adapter=_AdvisorFakeModel(),
                                  executor=_FakeExecutor(), prompt_profile=profile,
                                  engineer_prompt_profile=engineer_profile)
            try:
                proposed = session.goal_action(request)
                proposal = proposed["proposal"]
                with patch("harness.tools.web_chat.server.atomic_json",
                           side_effect=OSError("disk full")):
                    failed = session.goal_action({"action": "approve_plan", **proposal})
                self.assertFalse(failed["ok"])
                self.assertEqual(failed["error_code"], "proposal_unavailable")
                self.assertTrue(session._proposal_persistence_broken)
                self.assertIsNone(session._goal_proposal)
                self.assertIsNone(session.goal_contract_bundle)
            finally:
                session.close()

    def test_start_engineer_batch_accepts_single_task_subset_in_request_order(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle(
                "batch-first", profile, step_id="step-a",
                path="workspace/a.txt", intent_id="intent-a")
            second = self._bundle(
                "batch-second", profile, step_id="step-b",
                path="workspace/b.txt", intent_id="intent-b")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [second.engineer_envelope.task_id],
                    "max_turns": 2,
                    "max_request_attempts": 3,
                    "max_model_tokens": 1024,
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["durability"], "sqlite_batch_metadata")
                self.assertEqual(result["recovery_scope"], "metadata_discovery_only")
                self.assertEqual(len(bridge.calls), 1)
                self.assertEqual(bridge.calls[0][1]["max_turns"], 2)
                self.assertEqual(
                    bridge.calls[0][1]["max_request_attempts"], 3)
                self.assertEqual(
                    bridge.calls[0][1]["max_model_tokens"], 1024)
                self.assertIsInstance(bridge.calls[0][1]["batch_id"], str)
                self.assertTrue(bridge.calls[0][1]["batch_id"])
                self.assertEqual(
                    [item.task_id for item in bridge.calls[0][0]],
                    [second.engineer_envelope.task_id],
                )
                self.assertEqual(
                    [child["task_id"] for child in result["children"]],
                    [second.engineer_envelope.task_id],
                )
                self.assertEqual(
                    [child["envelope_hash"] for child in result["children"]],
                    [second.envelope_hash],
                )
                self.assertEqual(
                    [child["prompt_profile_id"] for child in result["children"]],
                    [profile.prompt_id],
                )
                self.assertEqual(
                    [child["prompt_profile_version"] for child in result["children"]],
                    [profile.prompt_version],
                )
                self.assertEqual(
                    [child["prompt_profile_model_id"] for child in result["children"]],
                    [profile.model_id],
                )
                self.assertEqual(
                    [child["prompt_profile_template_sha256"]
                     for child in result["children"]],
                    [profile.template_sha256],
                )
                self.assertEqual(
                    bridge.metadata[0][0]["path_allowlist"], ["workspace/b.txt"])
                event = next(item for item in session.hub.snapshot()
                             if item["kind"] == "engineer_batch_started")
                self.assertEqual(event["children"], result["children"])
                self.assertEqual(event["durability"], "sqlite_batch_metadata")
                self.assertEqual(event["recovery_scope"], "metadata_discovery_only")
                self.assertEqual(event["run_id"], "parent-run")
                self.assertIn("engineer_batch_started", GOAL_EVENT_KINDS)
                bridge.futures[0].done_state = True
                self.assertEqual(result["children"][0]["status"], "running")
                serialized = json.dumps(result, ensure_ascii=False)
                for forbidden in (
                        "只读取授权文件", "authorized-file-body", "tool-output",
                        "sk-live-1234567890"):
                    self.assertNotIn(forbidden, serialized)
                ledger = session.store.get_engineer_batch(result["batch_id"])
                self.assertIsNotNone(ledger)
                self.assertEqual(ledger["status"], "running")
                self.assertEqual(
                    ledger["runtime_config"],
                    {
                        "max_turns": 2,
                        "max_request_attempts": 3,
                        "max_model_tokens": 1024,
                    },
                )
                self.assertEqual(
                    result["engineer_batches"][0]["runtime_config"],
                    ledger["runtime_config"],
                )
            finally:
                session.close()

    def test_start_engineer_batch_passes_independent_child_budgets(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle("budget-first", profile, step_id="step-a",
                                 path="workspace/a.txt", intent_id="intent-a")
            second = self._bundle("budget-second", profile, step_id="step-b",
                                  path="workspace/b.txt", intent_id="intent-b")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                budgets = {
                    first.engineer_envelope.task_id: {"max_model_tokens": 111},
                    second.engineer_envelope.task_id: {"max_model_tokens": 222},
                }
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                    "child_budgets": budgets,
                })
                self.assertTrue(result["ok"], (result, bridge.calls))
                call = bridge.calls[0][1]
                self.assertEqual(call["per_engineer_limits"], {
                    first.engineer_envelope.task_id: {
                        "max_turns": 0, "max_request_attempts": None,
                        "max_model_tokens": 111},
                    second.engineer_envelope.task_id: {
                        "max_turns": 0, "max_request_attempts": None,
                        "max_model_tokens": 222},
                })
                self.assertEqual(
                    [child["budget"]["max_model_tokens"] for child in result["children"]],
                    [111, 222])
                ledger = session.store.get_engineer_batch(result["batch_id"])
                self.assertEqual(
                    ledger["runtime_config"]["per_engineer_limits"],
                    call["per_engineer_limits"])
            finally:
                session.close()

    def test_start_engineer_batch_rejects_budget_contract_mismatch(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "budget-contract-mismatch", profile,
                budget_contract=EngineerBudgetContract(max_model_tokens=111),
            )
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                    "child_budgets": {
                        bundle.engineer_envelope.task_id:
                        {"max_model_tokens": 222},
                    },
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "invalid_child_budgets")
                self.assertFalse(bridge.calls)
            finally:
                session.close()

    def test_start_engineer_batch_accepts_matching_budget_contract(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "budget-contract-match", profile,
                budget_contract=EngineerBudgetContract(max_model_tokens=111,
                                                       max_attempts=2),
            )
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                    "child_budgets": {
                        bundle.engineer_envelope.task_id: {
                            "max_model_tokens": 111,
                            "max_request_attempts": 2,
                        },
                    },
                })
                self.assertTrue(result["ok"], result)
                self.assertEqual(
                    result["children"][0]["budget"]["max_model_tokens"], 111)
                self.assertEqual(
                    result["children"][0]["budget"]["max_request_attempts"], 2)
            finally:
                session.close()

    def test_start_engineer_batch_requires_budget_for_selected_contract(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "budget-contract-required", profile,
                budget_contract=EngineerBudgetContract(max_model_tokens=111),
            )
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                session.subagent_bridge = _BatchBridge()
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "invalid_child_budgets")
            finally:
                session.close()

    def test_start_engineer_batch_budget_validation_ignores_unselected_bundle(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            selected = self._bundle(
                "budget-selected", profile, step_id="step-selected",
                intent_id="intent-selected",
                budget_contract=EngineerBudgetContract(max_model_tokens=111),
            )
            unselected = self._bundle(
                "budget-unselected", profile, step_id="step-unselected",
                path="workspace/b.txt", intent_id="intent-unselected",
                budget_contract=EngineerBudgetContract(max_model_tokens=222),
            )
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (selected, unselected))
                session.subagent_bridge = _BatchBridge()
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [selected.engineer_envelope.task_id],
                    "child_budgets": {
                        selected.engineer_envelope.task_id:
                        {"max_model_tokens": 111},
                    },
                })
                self.assertTrue(result["ok"], result)
                self.assertEqual(len(result["children"]), 1)
            finally:
                session.close()

    def test_start_engineer_batch_rejects_unknown_child_budget_task(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle("budget-invalid", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (first,))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id],
                    "child_budgets": {"unknown-task": {"max_model_tokens": 1}},
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "invalid_child_budgets")
                self.assertFalse(bridge.calls)
            finally:
                session.close()

    def test_recovery_budget_binding_rejects_persisted_mismatch(self):
        bundle = self._bundle(
            "recovery-budget-mismatch",
            budget_contract=EngineerBudgetContract(max_model_tokens=111),
        )
        reason = ChatSession._engineer_batch_budget_mismatch(
            {
                "task_ids": [bundle.engineer_envelope.task_id],
                "runtime_config": {"per_engineer_limits": {
                    bundle.engineer_envelope.task_id: {
                        "max_model_tokens": 222,
                        "max_request_attempts": None,
                    },
                }},
            },
            {bundle.engineer_envelope.task_id: bundle},
        )
        self.assertEqual(reason, "engineer_batch_budget_contract_mismatch")

    def test_recovery_budget_binding_rejects_missing_persisted_budget(self):
        bundle = self._bundle(
            "recovery-budget-missing",
            budget_contract=EngineerBudgetContract(max_model_tokens=111),
        )
        reason = ChatSession._engineer_batch_budget_mismatch(
            {"task_ids": [bundle.engineer_envelope.task_id],
             "runtime_config": {}},
            {bundle.engineer_envelope.task_id: bundle},
        )
        self.assertEqual(reason, "engineer_batch_per_engineer_limits_missing")

    def test_terminal_marker_promotion_keeps_budget_tampering_in_recovery(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle(
                "recovery-budget-integrated", profile,
                budget_contract=EngineerBudgetContract(max_model_tokens=111),
            )
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session.goal_contract_bundle = bundle
                session._goal_proposal = {
                    "status": "approved", "proposal_id": "proposal-1",
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "bundle_set_hash": session.goal_contract_bundle_set.bundle_set_hash,
                    "bundles": [bundle.to_dict()],
                }
                session.store.create_engineer_batch(
                    session.session_id, "batch-budget-integrated",
                    bundle.engineer_envelope.goal_id, "parent-run", "proposal-1",
                    session.goal_contract_bundle_set.bundle_set_hash,
                    [bundle.engineer_envelope.task_id], status="starting",
                    runtime_config={"per_engineer_limits": {
                        bundle.engineer_envelope.task_id: {
                            "max_model_tokens": 222,
                            "max_request_attempts": None,
                        },
                    }},
                )
                session.store.update_engineer_batch(
                    session.session_id, "batch-budget-integrated", "running",
                    children=[{
                        "child_id": "child-budget-integrated",
                        "task_id": bundle.engineer_envelope.task_id,
                        "generation": bundle.engineer_envelope.generation,
                        "envelope_hash": bundle.envelope_hash,
                        "prompt_profile_id": profile.prompt_id,
                        "prompt_profile_version": profile.prompt_version,
                        "prompt_profile_model_id": profile.model_id,
                        "prompt_profile_template_sha256": profile.template_sha256,
                        "status": "running",
                    }], expected_status="starting")
                session.store.record_engineer_terminal_marker(
                    session.session_id, "batch-budget-integrated",
                    "child-budget-integrated", bundle.engineer_envelope.task_id,
                    bundle.engineer_envelope.generation, bundle.envelope_hash,
                    "completed", "child-run-budget-integrated", [])
                session._promote_engineer_terminal_markers()
                batch = session.store.get_engineer_batch("batch-budget-integrated")
                self.assertEqual(batch["status"], "recovery_required")
                self.assertEqual(
                    batch["recovery_reason"],
                    "engineer_batch_budget_contract_mismatch")
            finally:
                session.close()

    def _assert_parallel_write_path_conflict(
            self, label: str, first_path: str, second_path: str) -> None:
        profile = self._engineer_profile()
        with TemporaryDirectory() as tmp:
            first = self._bundle(
                f"path-conflict-{label}-a", profile, path=first_path,
                step_id=f"step-conflict-{label}-a", tool_name="write_file")
            second = self._bundle(
                f"path-conflict-{label}-b", profile, path=second_path,
                intent_id=f"intent-{label}-b",
                step_id=f"step-conflict-{label}-b", tool_name="write_file")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "invalid_engineer_path_conflict")
                self.assertFalse(bridge.calls)
            finally:
                session.close()

    def test_parallel_exact_write_path_conflict_rejected(self):
        self._assert_parallel_write_path_conflict(
            "exact", "workspace/shared.txt", "workspace/shared.txt")

    def test_parallel_parent_child_write_path_conflict_rejected(self):
        self._assert_parallel_write_path_conflict(
            "parent", "workspace", "workspace/nested.txt")

    def test_parallel_write_path_aliases_rejected_before_dispatch(self):
        profile = self._engineer_profile()
        with TemporaryDirectory() as tmp:
            absolute = str((Path(tmp) / "workspace" / "shared.txt").resolve())
            first = self._bundle(
                "path-alias-a", profile, path="workspace/shared.txt",
                step_id="step-alias-a", tool_name="write_file")
            second = self._bundle(
                "path-alias-b", profile,
                path="workspace/../workspace/shared.txt",
                intent_id="intent-alias-b", step_id="step-alias-b",
                tool_name="write_file")
            absolute_bundle = self._bundle(
                "path-alias-c", profile, path=absolute,
                intent_id="intent-alias-c", step_id="step-alias-c",
                tool_name="write_file")
            for bundles in ((first, second), (first, absolute_bundle)):
                session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                      executor=_FakeExecutor())
                try:
                    proposal = self._persist_approved_batch_proposal(
                        session, bundles)
                    bridge = _BatchBridge()
                    session.subagent_bridge = bridge
                    session.busy = True
                    session.active_run_id = "parent-run"
                    result = session.goal_action({
                        "action": "start_engineer_batch",
                        "proposal_id": proposal["proposal_id"],
                        "bundle_set_hash": proposal["bundle_set_hash"],
                        "task_ids": [bundle.engineer_envelope.task_id
                                     for bundle in bundles],
                    })
                    self.assertFalse(result["ok"])
                    self.assertEqual(
                        result["error_code"], "invalid_engineer_path_conflict")
                    self.assertFalse(bridge.calls)
                finally:
                    session.close()

    def test_parallel_write_symlink_target_conflict_rejected(self):
        profile = self._engineer_profile()
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            target = workspace / "target.txt"
            link = workspace / "link.txt"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink unavailable: {exc}")
            first = self._bundle(
                "path-symlink-a", profile, path="workspace/target.txt",
                step_id="step-symlink-a", tool_name="write_file")
            second = self._bundle(
                "path-symlink-b", profile, path="workspace/link.txt",
                intent_id="intent-symlink-b", step_id="step-symlink-b",
                tool_name="write_file")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "invalid_engineer_path_conflict")
                self.assertFalse(bridge.calls)
            finally:
                session.close()

    def test_parallel_read_shared_path_remains_allowed(self):
        profile = self._engineer_profile()
        first = self._bundle("path-shared-read-a", profile,
                             step_id="step-shared-read-a")
        second = self._bundle(
            "path-shared-read-b", profile, intent_id="intent-shared-read-b",
            step_id="step-shared-read-b")
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                })
                self.assertTrue(result["ok"], result)
                self.assertEqual(len(bridge.calls), 1)
            finally:
                session.close()

    def test_parallel_read_only_tools_share_parent_path(self):
        profile = self._engineer_profile()
        first = self._bundle(
            "path-shared-list-a", profile, path="workspace",
            step_id="step-shared-list-a", tool_name="list_dir")
        second = self._bundle(
            "path-shared-list-b", profile, path="workspace/nested",
            intent_id="intent-shared-list-b", step_id="step-shared-list-b",
            tool_name="list_dir")
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                })
                self.assertTrue(result["ok"], result)
                self.assertEqual(len(bridge.calls), 1)
            finally:
                session.close()

    def test_start_engineer_batch_restart_discovers_batch(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-restart", profile)
            first = ChatSession(Path(tmp), adapter=_FakeModel(),
                                executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(first, (bundle,))
                with first.lock:
                    first._goal.update(
                        objective="restart engineer batch",
                        acceptance="batch metadata is discoverable",
                        phase="run", next_action="model_run", generation=1,
                        beat_count=1, checkpoint_ref="", evidence_refs=[],
                        owner="advisor", run_id="parent-run", reason="",
                        can_resume=False, execution=None, task_id="",
                        task_status="", task_generation=None,
                        intent_hash=bundle.intent_hash,
                        envelope_hash=bundle.envelope_hash,
                        handoff_id=bundle.handoff_id,
                        last_grade=None,
                    )
                    self.assertTrue(first._persist_goal_locked())
                    (first.journal_dir / "goal-state.json").write_text(
                        json.dumps(first._goal_copy_locked(), ensure_ascii=False),
                        encoding="utf-8",
                    )
                bridge = _BatchBridge()
                first.subagent_bridge = bridge
                first.busy = True
                first.active_run_id = "parent-run"
                started = first.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                self.assertEqual(started["durability"], "sqlite_batch_metadata")
                self.assertEqual(started["recovery_scope"], "metadata_discovery_only")
                self.assertEqual(
                    first.goal_snapshot()["engineer_batches"][0]["status"],
                    "running",
                )
                first.close()
                first = None

                second = ChatSession(Path(tmp), adapter=_FakeModel(),
                                     executor=_FakeExecutor())
                try:
                    snapshot = second.goal_snapshot()
                    self.assertEqual(snapshot["goal"]["status"], "recovery_required")
                    self.assertEqual(len(snapshot["engineer_batches"]), 1)
                    batch = snapshot["engineer_batches"][0]
                    self.assertEqual(batch["status"], "recovery_required")
                    self.assertEqual(
                        batch["children"][0]["status"], "needs_reconciliation")
                    self.assertEqual(
                        batch["recovery_reason"],
                        "restarted_before_engineer_recovery",
                    )
                    recovered = second.recover_session()
                    self.assertIn("engineer_batches", recovered)
                    self.assertEqual(
                        recovered["engineer_batches"][0]["status"],
                        "recovery_required",
                    )
                    self.assertNotIn("raw_prompt", json.dumps(snapshot))
                finally:
                    second.close()
            finally:
                if first is not None:
                    first.close()

    def test_goal_recover_blocks_restarted_engineer_batch_without_authoritative_receipt(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-recover-gate", profile)
            first = ChatSession(Path(tmp), adapter=_FakeModel(),
                                executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(first, (bundle,))
                with first.lock:
                    first._goal.update(
                        objective="recover engineer batch safely",
                        acceptance="authoritative receipt required",
                        phase="run", next_action="model_run", generation=1,
                        beat_count=1, checkpoint_ref="", evidence_refs=[],
                        owner="advisor", run_id="parent-run", reason="",
                        can_resume=False, execution=None, task_id="",
                        task_status="", task_generation=None,
                        intent_hash=bundle.intent_hash,
                        envelope_hash=bundle.envelope_hash,
                        handoff_id=bundle.handoff_id,
                        last_grade=None,
                    )
                    self.assertTrue(first._persist_goal_locked())
                    (first.journal_dir / "goal-state.json").write_text(
                        json.dumps(first._goal_copy_locked(), ensure_ascii=False),
                        encoding="utf-8",
                    )
                bridge = _BatchBridge()
                first.subagent_bridge = bridge
                first.busy = True
                first.active_run_id = "parent-run"
                started = first.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                first.close()
                first = None

                second = ChatSession(Path(tmp), adapter=_FakeModel(),
                                     executor=_FakeExecutor())
                try:
                    with patch.object(
                            second, "recover_session",
                            side_effect=AssertionError("session recovery must be gated")) as recover, \
                         patch.object(
                             second, "_start_durable_goal",
                             side_effect=AssertionError("runner must be gated")) as start:
                        result = second.goal_action({
                            "action": "recover", "owner": "recovery-test",
                        })
                    self.assertFalse(result["ok"])
                    self.assertEqual(
                        result["error_code"], "engineer_batch_recovery_required")
                    goal = result["goal"]
                    self.assertEqual(goal["status"], "needs_reconciliation")
                    self.assertEqual(goal["phase"], "reconciliation")
                    self.assertEqual(goal["next_action"], "reconcile_engineer_batch")
                    self.assertFalse(goal["can_resume"])
                    self.assertEqual(
                        goal["failure_classification"],
                        ENGINEER_BATCH_RECOVERY_REQUIRED)
                    self.assertEqual(
                        goal["reason"],
                        "engineer batch recovery requires an authoritative receipt",
                    )
                    batch = result["engineer_batches"][0]
                    self.assertEqual(batch["status"], "recovery_required")
                    self.assertEqual(
                        batch["children"][0]["status"], "needs_reconciliation")
                    recover.assert_not_called()
                    start.assert_not_called()
                    event = next(
                        item for item in reversed(second.hub.snapshot())
                        if item["kind"] == "goal_recovery")
                    self.assertEqual(
                        event["recovery_blocked"],
                        "engineer_batch_recovery_required",
                    )
                    self.assertEqual(event["engineer_batches"], result["engineer_batches"])
                    state_event = next(
                        item for item in reversed(second.hub.snapshot())
                        if item["kind"] == "goal_state")
                    self.assertEqual(
                        state_event["goal"]["status"], "needs_reconciliation")
                    self.assertEqual(
                        state_event["goal"]["next_action"],
                        "reconcile_engineer_batch",
                    )
                    recovery_result = next(
                        item for item in reversed(second.hub.snapshot())
                        if item["kind"] == "goal_recovery_result")
                    self.assertFalse(recovery_result["ok"])
                    self.assertEqual(
                        recovery_result["error"],
                        "engineer batch recovery requires an authoritative receipt",
                    )
                finally:
                    second.close()
            finally:
                if first is not None:
                    first.close()

    def test_goal_recover_finalizes_queued_receipt_with_parent_verifier_fallback(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("batch-recover-completed-with-verifier",
                                  self._engineer_profile())
            model = _FakeModel()
            session = ChatSession(Path(tmp), adapter=model,
                                  executor=_FakeExecutor())
            try:
                task_id = bundle.engineer_envelope.task_id
                batch_id = "batch-completed-with-verifier"
                child_id = "child-1"
                bundle_set = GoalContractBundleSet((bundle,))
                grade = BinaryGrade.from_envelope(
                    bundle.engineer_envelope,
                    (BinaryScore("exists", 1, ("tool_success",)),),
                    "automated_check",
                )
                receipt = EngineerReceipt.issue(
                    batch_id=batch_id, child_id=child_id,
                    envelope=bundle.engineer_envelope, status="completed",
                    grade=grade)
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = bundle_set
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile_engineer_batch", "can_resume": False,
                    "reason": "task_status_mismatch",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "needs_reconciliation",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                }
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="queued",
                    checkpoint_ref="cp-receipt")
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile_engineer_batch",
                    reason="task_status_mismatch",
                    intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash,
                    handoff_id=bundle.handoff_id, task_id=task_id,
                    task_generation=1, checkpoint_ref="cp-receipt",
                    pending_task_start={
                        "task_id": task_id, "generation": 1,
                        "checkpoint_ref": "cp-receipt",
                        "reason": "runtime_start_intent",
                    },
                )
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
                session.engineer_batch_verifier = lambda projection: {
                    "verified": True, "evidence_refs": ["tool_success"]}
                session._goal_adapter = None
                batch = {
                    "batch_id": batch_id,
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "completed",
                    "bundle_set_hash": bundle_set.bundle_set_hash,
                    "children": [{
                        "child_id": child_id, "task_id": task_id,
                        "generation": 1,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "completed",
                        "grade": grade.to_dict(),
                        "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }],
                }
                with patch.object(session, "_engineer_batches_projection",
                                  return_value=[batch]), \
                     patch.object(session, "recover_session",
                                  side_effect=AssertionError("model recovery must not start")) as recover, \
                     patch.object(session, "_start_durable_goal",
                                  side_effect=AssertionError("new Goal run must not start")) as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "receipt-verifier-test",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["reconciled"])
                self.assertEqual(result["goal"]["status"], "completed")
                self.assertEqual(result["goal"]["generation"], 1)
                self.assertEqual(result["goal"]["reason"], "verified")
                self.assertEqual(session.store.get_task(task_id)["status"],
                                 "completed")
                self.assertEqual(model.calls, 0)
                recover.assert_not_called()
                start.assert_not_called()
                with patch.object(session, "recover_session",
                                  side_effect=AssertionError("second recover must not start model")) as recover2, \
                     patch.object(session, "_start_durable_goal",
                                  side_effect=AssertionError("second recover must not start Goal")) as start2:
                    second = session.goal_action({
                        "action": "recover", "owner": "receipt-verifier-test-2",
                    })
                self.assertTrue(second["ok"])
                self.assertEqual(second["goal"]["status"], "completed")
                self.assertEqual(second["goal"]["generation"], 1)
                recover2.assert_not_called()
                start2.assert_not_called()
            finally:
                session.close()

    def test_goal_recover_blocks_completed_receipt_without_parent_verifier(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("batch-recover-completed-no-verifier",
                                  self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                receipt = EngineerReceipt.issue(
                    batch_id="batch-completed-no-verifier", child_id="child-1",
                    envelope=bundle.engineer_envelope, status="completed")
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": bundle.engineer_envelope.generation,
                    "contract_bound": True, "status": "needs_reconciliation",
                    "phase": "reconciliation", "next_action": "reconcile",
                    "can_resume": False, "reason": "task_generation_mismatch",
                    "objective": "recover completed receipt",
                    "acceptance": "parent verifier required",
                }
                batch = {
                    "batch_id": "batch-completed-no-verifier",
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "completed",
                    "children": [{
                        "child_id": "child-1",
                        "task_id": bundle.engineer_envelope.task_id,
                        "generation": bundle.engineer_envelope.generation,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "completed",
                        "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }],
                }
                with patch.object(session, "_engineer_batches_projection",
                                  return_value=[batch]), \
                     patch.object(session, "recover_session") as recover, \
                     patch.object(session, "_start_durable_goal") as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "receipt-test",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"],
                                 "engineer_batch_verifier_required")
                self.assertEqual(result["goal"]["status"],
                                 "needs_reconciliation")
                recover.assert_not_called()
                start.assert_not_called()
            finally:
                session.close()

    def test_engineer_batch_verifier_descriptor_rejects_raw_callable_override(self):
        bundle = self._bundle(
            "batch-verifier-mismatch",
            self._engineer_profile(),
            required_evidence=("verifier:batch-check",),
        )
        other = self._bundle(
            "batch-verifier-mismatch-other",
            self._engineer_profile(),
            step_id="step-2",
            path="workspace/other.txt",
            required_evidence=("verifier:other-check",),
        )
        descriptor = VerifierDescriptor(
            "tests.engineer_batch_mismatch",
            "1",
            _rubric_hash(other.engineer_envelope),
        )
        raw_calls = []
        registered_calls = []

        def raw_verifier(projection):
            raw_calls.append(projection)
            return {
                "verified": True,
                "evidence_refs": ["verifier:batch-check"],
            }

        def registered_verifier(projection):
            registered_calls.append(projection)
            return {
                "verified": True,
                "evidence_refs": ["verifier:batch-check"],
            }

        registry = VerifierRegistry()
        registry.register(descriptor, registered_verifier)
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp),
                adapter=_FakeModel(),
                executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                engineer_batch_verifier=raw_verifier,
                engineer_batch_verifier_descriptor=descriptor,
                engineer_batch_verifier_registry=registry,
            )
            try:
                self.assertIs(
                    session.engineer_batch_verifier, registered_verifier)
                self.assertIsNot(session.engineer_batch_verifier, raw_verifier)
                self.assertEqual(
                    session._engineer_batch_verifier_binding_for_bundle(bundle),
                    (None, None),
                )
                blocked = session._goal_verifier_capability_error(
                    (bundle,), mode="batch", selected_bundle=bundle)
                self.assertIsNotNone(blocked)
                self.assertEqual(
                    blocked["error_code"], "engineer_batch_verifier_required")
                adapter = WebGoalTaskAdapter(
                    session,
                    goal_id=bundle.engineer_envelope.goal_id,
                    prompt="continue",
                    contract_bundle=bundle,
                )
                self.assertIsNone(
                    adapter._engineer_batch_verifier_verdict())
                self.assertEqual(raw_calls, [])
                self.assertEqual(registered_calls, [])
            finally:
                session.close()

    def test_engineer_verified_evidence_rejects_mismatched_batch_verifier(self):
        bundle = self._bundle(
            "batch-evidence-mismatch",
            self._engineer_profile(),
            required_evidence=("verifier:batch-check",),
        )
        other = self._bundle(
            "batch-evidence-mismatch-other",
            self._engineer_profile(),
            step_id="step-2",
            path="workspace/other.txt",
            required_evidence=("verifier:other-check",),
        )
        descriptor = VerifierDescriptor(
            "tests.engineer_batch_evidence",
            "1",
            _rubric_hash(other.engineer_envelope),
        )
        raw_calls = []
        registered_calls = []

        def raw_verifier(*args):
            raw_calls.append(args)
            return ("verifier:batch-check",)

        def registered_verifier(*args):
            registered_calls.append(args)
            return ("verifier:batch-check",)

        registry = VerifierRegistry()
        registry.register(descriptor, registered_verifier)
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp),
                adapter=_FakeModel(),
                executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                engineer_batch_verifier=raw_verifier,
                engineer_batch_verifier_descriptor=descriptor,
                engineer_batch_verifier_registry=registry,
            )
            try:
                self.assertEqual(
                    session.subagent_bridge._engineer_verified_evidence(
                        bundle.engineer_envelope, "child-1"),
                    set(),
                )
                self.assertEqual(raw_calls, [])
                self.assertEqual(registered_calls, [])
            finally:
                session.close()

    def test_restart_batch_verifier_descriptor_failure_blocks_raw_callable(self):
        for case in ("corrupt", "mismatch"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                bundle = self._bundle(
                    f"batch-restart-{case}",
                    self._engineer_profile(),
                    required_evidence=("tool_success",),
                )
                other = self._bundle(
                    f"batch-restart-{case}-other",
                    self._engineer_profile(),
                    step_id="step-2",
                    path="workspace/other.txt",
                    required_evidence=("other:evidence",),
                )
                correct_descriptor = VerifierDescriptor(
                    "tests.engineer_batch_restart",
                    "1",
                    _rubric_hash(bundle.engineer_envelope),
                )
                mismatch_descriptor = VerifierDescriptor(
                    "tests.engineer_batch_restart",
                    "1",
                    _rubric_hash(other.engineer_envelope),
                )
                persisted_descriptor = (
                    {"invalid": True}
                    if case == "corrupt"
                    else mismatch_descriptor.to_dict()
                )
                first = ChatSession(
                    Path(tmp),
                    adapter=_FakeModel(),
                    executor=_FakeExecutor(),
                )
                try:
                    first.goal_contract_bundle = bundle
                    first.goal_contract_bundle_set = GoalContractBundleSet(
                        (bundle,))
                    first._goal = {
                        "goal_id": bundle.engineer_envelope.goal_id,
                        "generation": 1,
                        "contract_bound": True,
                        "status": "needs_reconciliation",
                        "phase": "reconciliation",
                        "next_action": "reconcile",
                        "can_resume": False,
                        "reason": "task_status_mismatch",
                        "objective": bundle.intent_slice.objective,
                        "acceptance": bundle.intent_slice.acceptance,
                        "task_id": bundle.engineer_envelope.task_id,
                        "task_status": "needs_reconciliation",
                        "task_generation": 1,
                        "intent_hash": bundle.intent_hash,
                        "envelope_hash": bundle.envelope_hash,
                        "handoff_id": bundle.handoff_id,
                        "verifier_descriptor": persisted_descriptor,
                    }
                    with first.lock:
                        self.assertTrue(first._persist_goal_locked())
                finally:
                    first.close()

                raw_calls = []
                registry = VerifierRegistry()
                registry.register(correct_descriptor, lambda _projection: {
                    "verified": True,
                    "evidence_refs": ["tool_success"],
                })

                def raw_verifier(projection):
                    raw_calls.append(projection)
                    return {
                        "verified": True,
                        "evidence_refs": ["tool_success"],
                    }

                reopened = ChatSession(
                    Path(tmp),
                    adapter=_FakeModel(),
                    executor=_FakeExecutor(),
                    goal_contract_bundle=bundle,
                    engineer_batch_verifier=raw_verifier,
                    engineer_batch_verifier_registry=registry,
                )
                try:
                    self.assertIsNone(reopened.engineer_batch_verifier)
                    receipt = EngineerReceipt.issue(
                        batch_id=f"batch-restart-{case}",
                        child_id="child-1",
                        envelope=bundle.engineer_envelope,
                        status="completed",
                    )
                    batch = {
                        "batch_id": f"batch-restart-{case}",
                        "goal_id": bundle.engineer_envelope.goal_id,
                        "status": "completed",
                        "children": [{
                            "child_id": "child-1",
                            "task_id": bundle.engineer_envelope.task_id,
                            "generation": 1,
                            "envelope_hash": (
                                bundle.engineer_envelope.envelope_hash),
                            "status": "completed",
                            "receipt_hash": receipt.receipt_hash,
                            "receipt_authority": receipt.authority,
                        }],
                    }
                    with patch.object(
                            reopened,
                            "_engineer_batches_projection",
                            return_value=[batch],
                    ), patch.object(reopened, "recover_session") as recover, \
                            patch.object(reopened, "_start_durable_goal") as start:
                        blocked = reopened.goal_action({
                            "action": "recover",
                            "owner": f"batch-binding-{case}",
                        })
                    self.assertFalse(blocked["ok"])
                    self.assertEqual(
                        blocked["error_code"],
                        "engineer_batch_verifier_required",
                    )
                    self.assertEqual(raw_calls, [])
                    recover.assert_not_called()
                    start.assert_not_called()
                finally:
                    reopened.close()

    def test_goal_recover_rebuilds_registered_verifier_from_descriptor(self):
        """A new session resolves only the persisted descriptor, never a callable."""
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("batch-cross-process-verifier", self._engineer_profile())
            descriptor = VerifierDescriptor(
                "tests.parent_receipt", "1", _rubric_hash(bundle.engineer_envelope))
            registry = VerifierRegistry()
            registry.register(descriptor, lambda _projection: {
                "verified": True, "evidence_refs": ["tool_success"]})
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                engineer_batch_verifier_descriptor=descriptor,
                engineer_batch_verifier_registry=registry)
            task_id = bundle.engineer_envelope.task_id
            batch_id = "batch-cross-process-verifier"
            receipt = EngineerReceipt.issue(
                batch_id=batch_id, child_id="child-1",
                envelope=bundle.engineer_envelope, status="completed")
            try:
                first.goal_contract_bundle = bundle
                first.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                first._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile", "can_resume": False,
                    "reason": "task_status_mismatch",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "needs_reconciliation",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                    "verifier_descriptor": descriptor.to_dict(),
                    "last_grade": None,
                }
                first.store.create_task(
                    first.session_id, task_id,
                    f"web-goal-request:{first.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="needs_reconciliation",
                    checkpoint_ref="cp-receipt")
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile",
                    reason="task_status_mismatch", intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash, handoff_id=bundle.handoff_id,
                    task_id=task_id, task_generation=1,
                    checkpoint_ref="cp-receipt",
                    pending_task_start={"task_id": task_id, "generation": 1,
                                        "checkpoint_ref": "cp-receipt",
                                        "reason": "runtime_start_intent"},
                )
                (first.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
                first._persist_goal_locked()
            finally:
                first.close()

            mismatch_registry = VerifierRegistry()
            mismatch_registry.register(
                VerifierDescriptor("tests.parent_receipt", "1", "a" * 64),
                lambda _projection: {"verified": True,
                                     "evidence_refs": ["tool_success"]})
            mismatch = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                engineer_batch_verifier_registry=mismatch_registry)
            try:
                self.assertIsNone(mismatch.engineer_batch_verifier)
                batch = {
                    "batch_id": batch_id, "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "completed", "children": [{
                        "child_id": "child-1", "task_id": task_id, "generation": 1,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "completed", "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }],
                }
                with patch.object(mismatch, "_engineer_batches_projection",
                                  return_value=[batch]), \
                     patch.object(mismatch, "recover_session") as recover, \
                     patch.object(mismatch, "_start_durable_goal") as start:
                    blocked = mismatch.goal_action({"action": "recover", "owner": "mismatch"})
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["error_code"], "engineer_batch_verifier_required")
                recover.assert_not_called()
                start.assert_not_called()
            finally:
                mismatch.close()

            model = _FakeModel()
            second = ChatSession(
                Path(tmp), adapter=model, executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
                engineer_batch_verifier_registry=registry)
            try:
                self.assertIsNotNone(second.engineer_batch_verifier)
                self.assertIsNone(second.goal_verifier)
                second._goal_adapter = SimpleNamespace(
                    contract_bundle=bundle,
                    _engineer_batch_verifier_verdict=lambda: (
                        True, ("tool_success",)),
                )
                batch = {
                    "batch_id": batch_id, "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "completed", "children": [{
                        "child_id": "child-1", "task_id": task_id, "generation": 1,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "completed", "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }],
                }
                with patch.object(second, "_engineer_batches_projection",
                                  return_value=[batch]), \
                     patch.object(second, "recover_session") as recover, \
                     patch.object(second, "_start_durable_goal") as start:
                    result = second.goal_action({"action": "recover", "owner": "new-process"})
                self.assertTrue(result["ok"])
                self.assertEqual(result["goal"]["status"], "completed")
                self.assertEqual(model.calls, 0)
                recover.assert_not_called()
                start.assert_not_called()
            finally:
                second.close()

    def test_cross_process_finalize_multi_bundle_restores_parent_and_batch(self):
        """跨进程spawn恢复必须从SQLite批次和Goal快照重建多Bundle父级。"""
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "cross-process-multi-parent", profile,
                step_id="cross-process-multi-parent-step",
                path="workspace/cross-process-parent.txt",
                intent_id="cross-process-multi-parent-intent",
                required_evidence=("tool_success",),
            )
            sibling = self._bundle(
                "cross-process-multi-sibling", profile,
                step_id="cross-process-multi-sibling-step",
                path="workspace/cross-process-sibling.txt",
                intent_id="cross-process-multi-sibling-intent",
                required_evidence=("verifier:cross-process-sibling",),
            )
            bundles = (parent, sibling)
            bundle_set = GoalContractBundleSet(bundles)
            descriptor = VerifierDescriptor(
                "tests.cross_process_multi_parent", "1",
                _rubric_hash(parent.engineer_envelope))
            registry = VerifierRegistry()
            registry.register(descriptor, _cross_process_multi_parent_verifier)
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id="cross-process-multi",
                engineer_batch_verifier_descriptor=descriptor,
                engineer_batch_verifier_registry=registry)
            try:
                proposal = self._persist_approved_batch_proposal(first, bundles)
                parent_grade = self._multi_bundle_grade(parent, "tool_success")
                parent_task_id = self._persist_parent_goal_projection(
                    first, parent,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_engineer_batch",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs)
                with first.lock:
                    first._goal["verifier_descriptor"] = descriptor.to_dict()
                    self.assertTrue(first._persist_goal_locked())
                completed = self._persist_completed_multi_bundle_batch(
                    first, bundles, proposal, "cross-process-multi-batch")
                self.assertEqual(completed["status"], "completed")
            finally:
                first.close()

            context = multiprocessing.get_context("spawn")
            wrong_descriptor = VerifierDescriptor(
                descriptor.verifier_id, descriptor.version, "0" * 64)
            wrong_queue = context.Queue()
            wrong_process = context.Process(
                target=_cross_process_multi_recover_worker,
                args=(str(tmp), "cross-process-multi",
                      wrong_descriptor.to_dict(), wrong_queue))
            wrong_process.start()
            wrong_process.join(30)
            self.assertFalse(wrong_process.is_alive())
            wrong_result = wrong_queue.get(timeout=5)
            self.assertNotIn("error", wrong_result)
            self.assertFalse(wrong_result["finalized"])
            self.assertNotEqual(wrong_result["status"], "completed")

            result_queue = context.Queue()
            process = context.Process(
                target=_cross_process_multi_recover_worker,
                args=(str(tmp), "cross-process-multi",
                      descriptor.to_dict(), result_queue))
            process.start()
            process.join(30)
            self.assertFalse(process.is_alive())
            result = result_queue.get(timeout=5)
            self.assertNotIn("error", result)
            self.assertTrue(result["finalized"])
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["phase"], "done")
            self.assertEqual(result["reason"], "verified")

            verify = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id="cross-process-multi",
                engineer_batch_verifier_registry=registry)
            try:
                self.assertEqual(
                    verify.goal_contract_bundle_set.bundle_set_hash,
                    bundle_set.bundle_set_hash)
                self.assertEqual(
                    verify.store.get_task(parent_task_id)["status"],
                    "completed")
            finally:
                verify.close()

    def test_cross_process_finalize_single_bundle_passes_safe_projection(self):
        """跨进程恢复必须先重建父 Goal 适配器再完成收尾。"""
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            evidence_refs = tuple(
                f"receipt-evidence-{index}" for index in range(1))
            bundles = tuple(
                self._bundle(
                    f"batch-cross-process-finalize-{index}", profile,
                    step_id=f"step-{index}",
                    path=f"workspace/file-{index}.txt",
                    intent_id=f"intent-web-{index}",
                    required_evidence=(evidence_refs[index],),
                )
                for index in range(1)
            )
            bundle_set = GoalContractBundleSet(bundles)
            parent_bundle = bundles[0]
            parent_grade = BinaryGrade.from_envelope(
                parent_bundle.engineer_envelope,
                (BinaryScore("exists", 1, (evidence_refs[0],)),),
                "automated_check",
            )
            descriptor = VerifierDescriptor(
                "tests.parent_receipt", "1",
                _rubric_hash(parent_bundle.engineer_envelope))
            verifier_inputs = []

            def parent_verifier(projection):
                # 注册的验证器只消费适配器的有界投影，不接受 SQLite 原始 grade。
                verifier_inputs.append(projection)
                children = [
                    child
                    for batch in projection["batches"]
                    for child in batch["children"]
                ]
                for child in children:
                    self.assertIn("evidence_refs", child)
                    self.assertNotIn("grade", child)
                refs = tuple(sorted({
                    ref
                    for child in children
                    for ref in child.get("evidence_refs", ())
                }))
                return {
                    "verified": refs == tuple(sorted(evidence_refs)),
                    "evidence_refs": list(refs),
                }

            first_registry = VerifierRegistry()
            first_registry.register(descriptor, parent_verifier)
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id="web-chat",
                engineer_batch_verifier_descriptor=descriptor,
                engineer_batch_verifier_registry=first_registry)
            batch_id = "batch-cross-process-finalize"
            task_id = parent_bundle.engineer_envelope.task_id
            try:
                proposal = self._persist_approved_batch_proposal(first, bundles)
                with first.lock:
                    first._goal.update(
                        goal_id=parent_bundle.engineer_envelope.goal_id,
                        objective=parent_bundle.intent_slice.objective,
                        acceptance=parent_bundle.intent_slice.acceptance,
                        status="paused", phase="verification",
                        next_action="verify", beat_count=0, generation=1,
                        checkpoint_ref="cp-cross-process",
                        evidence_refs=[evidence_refs[0]],
                        owner="advisor", run_id="parent-run",
                        reason="awaiting_verification", can_resume=True,
                        execution=None, task_id=task_id,
                        task_status="running", task_generation=1,
                        contract_bound=True,
                        intent_hash=parent_bundle.intent_hash,
                        envelope_hash=parent_bundle.envelope_hash,
                        handoff_id=parent_bundle.handoff_id,
                        last_grade=parent_grade.to_dict(),
                        verifier_descriptor=descriptor.to_dict(),
                    )
                    self.assertTrue(first._persist_goal_locked())
                first.store.create_task(
                    first.session_id, task_id,
                    f"web-goal-request:{first.session_id}:{parent_bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="running",
                    checkpoint_ref="cp-cross-process")
                state = GoalState(
                    status="paused",
                    goal_id=parent_bundle.engineer_envelope.goal_id,
                    objective=parent_bundle.intent_slice.objective,
                    acceptance=parent_bundle.intent_slice.acceptance,
                    phase="verification", next_action="verify",
                    reason="awaiting_verification",
                    intent_hash=parent_bundle.intent_hash,
                    envelope_hash=parent_bundle.envelope_hash,
                    handoff_id=parent_bundle.handoff_id,
                    task_id=task_id, task_generation=1,
                    checkpoint_ref="cp-cross-process",
                    evidence_refs=(evidence_refs[0],),
                    last_grade=parent_grade)
                (first.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False),
                    encoding="utf-8")
                self.assertTrue(
                    first.store.commit_task_turn_with_goal_snapshot(
                        task_id, 1, "running", "cp-cross-process",
                        state.to_dict()))
                with first.lock:
                    self.assertTrue(first._persist_goal_locked())

                first.store.create_engineer_batch(
                    first.session_id, batch_id,
                    parent_bundle.engineer_envelope.goal_id,
                    "parent-run", proposal["proposal_id"],
                    bundle_set.bundle_set_hash,
                    [bundle.engineer_envelope.task_id for bundle in bundles],
                    status="starting")
                receipts = []
                children = []
                for index, bundle in enumerate(bundles):
                    child_id = f"child-{index}"
                    grade = BinaryGrade.from_envelope(
                        bundle.engineer_envelope,
                        (BinaryScore(
                            "exists", 1, (evidence_refs[index],)),),
                        "automated_check")
                    receipt = EngineerReceipt.issue(
                        batch_id=batch_id, child_id=child_id,
                        envelope=bundle.engineer_envelope,
                        status="completed", grade=grade)
                    receipts.append(receipt)
                    children.append({
                        "child_id": child_id,
                        "task_id": bundle.engineer_envelope.task_id,
                        "generation": bundle.engineer_envelope.generation,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "prompt_profile_id": profile.prompt_id,
                        "prompt_profile_version": profile.prompt_version,
                        "prompt_profile_model_id": profile.model_id,
                        "prompt_profile_template_sha256": profile.template_sha256,
                        "status": "running",
                    })
                first.store.update_engineer_batch(
                    first.session_id, batch_id, "running", children=children,
                    expected_status="starting")
                reconciled = first.store.reconcile_engineer_batch(
                    first.session_id, batch_id,
                    children=[{
                        "child_id": receipt.child_id,
                        "status": receipt.status,
                        "generation": receipt.generation,
                        "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                        "grade": receipt.grade.to_dict(),
                    } for receipt in receipts],
                    expected_status="running",
                    evidence_allowlist={
                        receipt.child_id: receipt.evidence_refs
                        for receipt in receipts
                    },
                    rubric_hashes={
                        receipt.child_id: _rubric_hash(bundle.engineer_envelope)
                        for receipt, bundle in zip(receipts, bundles)
                    },
                    expected_generations={
                        receipt.child_id: receipt.generation
                        for receipt in receipts
                    })
                self.assertEqual(reconciled["status"], "completed")
                self.assertEqual(len(reconciled["children"]), 1)
                self.assertTrue(all(
                    child["grade"]["status"] == "accepted"
                    for child in reconciled["children"]))
                self.assertEqual(
                    sorted(child["receipt_hash"]
                           for child in reconciled["children"]),
                    sorted(receipt.receipt_hash for receipt in receipts))
            finally:
                first.close()

            second_registry = VerifierRegistry()
            second_registry.register(descriptor, parent_verifier)
            model = _FakeModel()
            second = ChatSession(
                Path(tmp), adapter=model, executor=_FakeExecutor(),
                session_id="web-chat",
                engineer_batch_verifier_registry=second_registry)
            try:
                self.assertIsInstance(
                    second.goal_contract_bundle_set, GoalContractBundleSet)
                self.assertIsNotNone(second.goal_contract_bundle)
                self.assertEqual(
                    second.goal_contract_bundle_set.bundle_set_hash,
                    bundle_set.bundle_set_hash)
                self.assertEqual(
                    len(second.goal_contract_bundle_set.bundles), 1)
                self.assertIsNotNone(second.engineer_batch_verifier)
                self.assertIsNone(second.goal_verifier)
                self.assertEqual(
                    second.engineer_batch_verifier_descriptor, descriptor)
                self.assertIsNone(second._goal_adapter)
                with patch.object(
                        second, "recover_session",
                        side_effect=AssertionError("model recovery must not start")) as recover, \
                     patch.object(
                         second, "_start_durable_goal",
                         side_effect=AssertionError("new Goal run must not start")) as start:
                    self.assertTrue(second._finalize_verified_engineer_goal())
                state = GoalState.from_dict(json.loads(
                    (second.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8")))
                self.assertEqual(state.status, "completed")
                self.assertEqual(
                    second.goal_snapshot()["goal"]["status"], "completed")
                self.assertEqual(
                    second.store.get_task(task_id)["status"], "completed")
                self.assertEqual(model.calls, 0)
                self.assertEqual(len(verifier_inputs), 1)
                recover.assert_not_called()
                start.assert_not_called()
            finally:
                second.close()

    def test_goal_recover_finalizes_completed_receipt_with_parent_verifier(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("batch-recover-completed-with-verifier",
                                  self._engineer_profile())
            model = _FakeModel()
            session = ChatSession(Path(tmp), adapter=model,
                                  executor=_FakeExecutor())
            try:
                task_id = bundle.engineer_envelope.task_id
                batch_id = "batch-completed-with-verifier"
                child_id = "child-1"
                receipt = EngineerReceipt.issue(
                    batch_id=batch_id, child_id=child_id,
                    envelope=bundle.engineer_envelope, status="completed")
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation", "phase": "reconciliation",
                    "next_action": "reconcile_engineer_batch", "can_resume": False,
                    "reason": "pending_task_start_requires_reconciliation",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "needs_reconciliation",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                }
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="needs_reconciliation",
                    checkpoint_ref="cp-receipt")
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile_engineer_batch",
                    reason="pending_task_start_requires_reconciliation",
                    intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash,
                    handoff_id=bundle.handoff_id, task_id=task_id,
                    task_generation=1, checkpoint_ref="cp-receipt",
                    pending_task_start={
                        "task_id": task_id, "generation": 1,
                        "checkpoint_ref": "cp-receipt",
                        "reason": "runtime_start_intent",
                    },
                )
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
                session.engineer_batch_verifier = lambda projection: {
                    "verified": True, "evidence_refs": ["tool_success"]}
                session._goal_adapter = SimpleNamespace(
                    contract_bundle=bundle,
                    _engineer_batch_verifier_verdict=lambda: (
                        True, ("tool_success",)),
                )
                batch = {
                    "batch_id": batch_id,
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "completed",
                    "children": [{
                        "child_id": child_id, "task_id": task_id,
                        "generation": 1,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "completed",
                        "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }],
                }
                with patch.object(session, "_engineer_batches_projection",
                                  return_value=[batch]), \
                     patch.object(session, "recover_session",
                                  side_effect=AssertionError("model recovery must not start")) as recover, \
                     patch.object(session, "_start_durable_goal",
                                  side_effect=AssertionError("new Goal run must not start")) as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "receipt-verifier-test",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["reconciled"])
                self.assertEqual(result["goal"]["status"], "completed")
                self.assertEqual(result["goal"]["generation"], 1)
                self.assertEqual(result["goal"]["reason"], "verified")
                self.assertEqual(session.store.get_task(task_id)["status"],
                                 "completed")
                self.assertEqual(model.calls, 0)
                recover.assert_not_called()
                start.assert_not_called()
            finally:
                session.close()

    def test_finalize_verified_engineer_goal_closes_running_parent_task(self):
        """Accepted child evidence may close the parent task's late transition."""
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("batch-running-parent", self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                task_id = bundle.engineer_envelope.task_id
                batch_id = "batch-running-parent"
                child_id = "child-running-parent"
                receipt = EngineerReceipt.issue(
                    batch_id=batch_id, child_id=child_id,
                    envelope=bundle.engineer_envelope, status="completed")
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "can_resume": True,
                    "reason": "awaiting_verification",
                    "objective": bundle.intent_slice.objective,
                    "acceptance": bundle.intent_slice.acceptance,
                    "task_id": task_id, "task_status": "running",
                    "task_generation": 1, "intent_hash": bundle.intent_hash,
                    "envelope_hash": bundle.envelope_hash,
                    "handoff_id": bundle.handoff_id,
                }
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:{bundle.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="running",
                    checkpoint_ref="cp-running")
                state = GoalState(
                    status="paused", goal_id=bundle.engineer_envelope.goal_id,
                    objective=bundle.intent_slice.objective,
                    acceptance=bundle.intent_slice.acceptance,
                    phase="verification", next_action="verify",
                    reason="awaiting_verification", intent_hash=bundle.intent_hash,
                    envelope_hash=bundle.envelope_hash, handoff_id=bundle.handoff_id,
                    task_id=task_id, task_generation=1,
                    checkpoint_ref="cp-running")
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
                session.engineer_batch_verifier = lambda projection: {
                    "verified": True, "evidence_refs": ["tool_success"]}
                session._goal_adapter = SimpleNamespace(
                    contract_bundle=bundle,
                    _engineer_batch_verifier_verdict=lambda: (
                        True, ("tool_success",)))
                batch = {
                    "batch_id": batch_id, "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "completed", "children": [{
                        "child_id": child_id, "task_id": task_id, "generation": 1,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "completed", "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }]}
                with patch.object(
                        session.store, "list_engineer_batches",
                        return_value=[{"goal_id": bundle.engineer_envelope.goal_id,
                                       "status": "running"}]):
                    self.assertFalse(session._finalize_verified_engineer_goal())
                with patch.object(session, "_engineer_batches_projection",
                                  return_value=[batch]):
                    self.assertTrue(session._finalize_verified_engineer_goal())
                self.assertEqual(session.store.get_task(task_id)["status"], "completed")
                self.assertEqual(session.goal_snapshot()["goal"]["status"], "completed")
            finally:
                session.close()

    def test_goal_recover_allows_recovery_with_bound_engineer_receipt(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("batch-recover-receipt", self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                batch_id = "batch-recover-receipt"
                child_id = "child-1"
                receipt = EngineerReceipt.issue(
                    batch_id=batch_id, child_id=child_id,
                    envelope=bundle.engineer_envelope, status="completed")
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": bundle.engineer_envelope.generation,
                    "contract_bound": True, "status": "paused",
                    "phase": "pause", "next_action": "recover",
                    "can_resume": True, "reason": "",
                    "objective": "recover with receipt", "acceptance": "receipt",
                }
                batch = {
                    "batch_id": batch_id,
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "recovery_required",
                    "children": [{
                        "child_id": child_id,
                        "task_id": bundle.engineer_envelope.task_id,
                        "generation": bundle.engineer_envelope.generation,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "completed",
                        "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }],
                }
                with patch.object(session, "_engineer_batches_projection",
                                  return_value=[batch]), \
                     patch.object(session, "recover_session",
                                  return_value={"ok": True}) as recover, \
                     patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "receipt-test",
                    })
                self.assertTrue(result["ok"])
                recover.assert_called_once_with()
                start.assert_called_once()
                self.assertTrue(result["resumed"])
            finally:
                session.close()

    def test_goal_recover_allows_needs_reconciliation_with_bound_receipt(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle("batch-recover-reconcile", self._engineer_profile())
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                batch_id = "batch-recover-reconcile"
                child_id = "child-reconcile"
                receipt = EngineerReceipt.issue(
                    batch_id=batch_id, child_id=child_id,
                    envelope=bundle.engineer_envelope, status="failed")
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session._goal = {
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "generation": 1,
                    "contract_bound": True, "status": "needs_reconciliation",
                    "phase": "reconciliation", "next_action": "reconcile",
                    "can_resume": False, "reason": "authoritative receipt added",
                    "objective": "recover after reconciliation", "acceptance": "receipt",
                }
                batch = {
                    "batch_id": batch_id,
                    "goal_id": bundle.engineer_envelope.goal_id,
                    "status": "recovery_required",
                    "children": [{
                        "child_id": child_id,
                        "task_id": bundle.engineer_envelope.task_id,
                        "generation": bundle.engineer_envelope.generation,
                        "envelope_hash": bundle.engineer_envelope.envelope_hash,
                        "status": "failed",
                        "receipt_hash": receipt.receipt_hash,
                        "receipt_authority": receipt.authority,
                    }],
                }
                with patch.object(session, "_engineer_batches_projection",
                                  return_value=[batch]), \
                     patch.object(session, "recover_session",
                                  return_value={"ok": True}) as recover, \
                     patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "reconcile-test",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["resumed"])
                recover.assert_called_once_with()
                start.assert_called_once()
                self.assertEqual(result["goal"]["generation"], 2)
            finally:
                session.close()

    def test_goal_recover_fails_closed_when_engineer_batch_metadata_is_unavailable(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "batch-metadata-unavailable",
                    "objective": "recover safely",
                    "acceptance": "batch metadata must be readable",
                    "status": "paused", "phase": "recovery",
                    "next_action": "recover", "generation": 1,
                    "can_resume": True, "reason": "",
                }
                with patch.object(
                        session.store, "list_engineer_batches",
                        side_effect=RuntimeError("database locked")), \
                     patch.object(
                         session, "recover_session",
                         side_effect=AssertionError("session recovery must be gated")) as recover, \
                     patch.object(
                         session, "_start_durable_goal",
                         side_effect=AssertionError("runner must be gated")) as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "recovery-test",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"],
                    "engineer_batch_recovery_unavailable")
                self.assertEqual(result["engineer_batches"], [])
                self.assertEqual(
                    result["goal"]["status"], "needs_reconciliation")
                self.assertEqual(
                    result["goal"]["next_action"],
                    "reconcile_engineer_batch")
                self.assertFalse(result["goal"]["can_resume"])
                self.assertEqual(
                    result["goal"]["reason"],
                    "engineer batch recovery metadata unavailable")
                recover.assert_not_called()
                start.assert_not_called()
                event = next(
                    item for item in reversed(session.hub.snapshot())
                    if item["kind"] == "goal_recovery")
                self.assertEqual(
                    event["recovery_blocked"],
                    "engineer_batch_recovery_unavailable")
                state_event = next(
                    item for item in reversed(session.hub.snapshot())
                    if item["kind"] == "goal_state")
                self.assertEqual(
                    state_event["goal"]["status"], "needs_reconciliation")
                recovery_result = next(
                    item for item in reversed(session.hub.snapshot())
                    if item["kind"] == "goal_recovery_result")
                self.assertFalse(recovery_result["ok"])
                self.assertEqual(
                    recovery_result["error"],
                    "engineer batch recovery metadata unavailable")
            finally:
                session.close()

    def test_goal_recover_rechecks_engineer_batches_before_starting_runner(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {
                    "goal_id": "batch-toctou",
                    "objective": "recover safely",
                    "acceptance": "batch state is stable before runner start",
                    "status": "paused", "phase": "recovery",
                    "next_action": "recover", "generation": 1,
                    "can_resume": True, "reason": "",
                }
                recovery_batch = {
                    "status": "recovery_required", "children": [],
                }
                calls = 0

                def projection(*, fail_closed=False):
                    nonlocal calls
                    calls += 1
                    return [] if calls == 1 else [recovery_batch]

                with patch.object(
                        session, "_engineer_batches_projection",
                        side_effect=projection) as project, \
                     patch.object(
                         session, "recover_session",
                         return_value={"ok": True}) as recover, \
                     patch.object(
                         session, "_start_durable_goal",
                         side_effect=AssertionError("runner must be gated")) as start:
                    result = session.goal_action({
                        "action": "recover", "owner": "recovery-test",
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"],
                    "engineer_batch_recovery_required")
                self.assertEqual(result["engineer_batches"], [recovery_batch])
                self.assertEqual(
                    result["goal"]["status"], "needs_reconciliation")
                self.assertGreaterEqual(calls, 2)
                self.assertGreaterEqual(project.call_count, 2)
                recover.assert_called_once()
                start.assert_not_called()
                event = next(
                    item for item in reversed(session.hub.snapshot())
                    if item["kind"] == "goal_recovery")
                self.assertEqual(
                    event["recovery_blocked"],
                    "engineer_batch_recovery_required")
            finally:
                session.close()

    def test_completed_goal_restart_marks_running_engineer_batch_without_starting_children(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-completed-goal-restart", profile)
            first = ChatSession(Path(tmp), adapter=_FakeModel(),
                                executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(first, (bundle,))
                child = {
                    "child_id": "child-1",
                    "task_id": bundle.engineer_envelope.task_id,
                    "envelope_hash": bundle.envelope_hash,
                    "prompt_profile_id": profile.prompt_id,
                    "status": "running",
                }
                first.store.create_engineer_batch(
                    first.session_id, "batch-completed-goal", proposal["goal_id"],
                    "parent-run", proposal["proposal_id"],
                    proposal["bundle_set_hash"], [bundle.engineer_envelope.task_id],
                )
                first.store.update_engineer_batch(
                    first.session_id, "batch-completed-goal", "running",
                    children=[child], expected_status="starting",
                )
                with first.lock:
                    first._goal.update(
                        objective="completed Goal with a running engineer batch",
                        acceptance="batch metadata is recovered",
                        status="completed", phase="done", next_action="",
                        generation=1, beat_count=1, checkpoint_ref="",
                        evidence_refs=[], owner="advisor", run_id="parent-run",
                        reason="", can_resume=False, execution=None, task_id="",
                        task_status="", task_generation=None,
                        intent_hash=bundle.intent_hash,
                        envelope_hash=bundle.envelope_hash,
                        handoff_id=bundle.handoff_id, last_grade=None,
                    )
                    self.assertTrue(first._persist_goal_locked())
                    (first.journal_dir / "goal-state.json").write_text(
                        json.dumps(first._goal_copy_locked(), ensure_ascii=False),
                        encoding="utf-8",
                    )
                first.close()
                first = None

                with patch(
                        "harness.tools.web_chat.server.WebSubagentBridge.start_engineers"
                ) as start_engineers:
                    second = ChatSession(Path(tmp), adapter=_FakeModel(),
                                         executor=_FakeExecutor())
                try:
                    snapshot = second.goal_snapshot()
                    self.assertEqual(snapshot["goal"]["status"], "completed")
                    batch = snapshot["engineer_batches"][0]
                    self.assertEqual(batch["status"], "recovery_required")
                    self.assertEqual(
                        batch["children"][0]["status"], "needs_reconciliation")
                    self.assertFalse(second.busy)
                    start_engineers.assert_not_called()
                finally:
                    second.close()
            finally:
                if first is not None:
                    first.close()

    def test_engineer_batch_monitor_reconciles_each_done_future_before_batch_completion(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle("batch-monitor-first", profile,
                                 step_id="step-a", path="workspace/a.txt",
                                 intent_id="intent-a")
            second = self._bundle("batch-monitor-second", profile,
                                  step_id="step-b", path="workspace/b.txt",
                                  intent_id="intent-b")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _AutoReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [
                        first.engineer_envelope.task_id,
                        second.engineer_envelope.task_id,
                    ],
                })
                self.assertTrue(started["ok"])
                child_ids = [child["child_id"] for child in started["children"]]
                bridge.futures[0].done_state = True

                deadline = time.monotonic() + 1.0
                while (time.monotonic() < deadline
                       and bridge.result_calls != [child_ids[0]]):
                    time.sleep(0.01)
                self.assertEqual(bridge.result_calls, [child_ids[0]])

                deadline = time.monotonic() + 1.0
                batch = None
                reconciled_event = None
                while time.monotonic() < deadline:
                    batch = session.store.get_engineer_batch(started["batch_id"])
                    events = [
                        event for event in session.hub.snapshot()
                        if (event.get("kind") == "engineer_batch_reconciled"
                            and event.get("batch_id") == started["batch_id"])
                    ]
                    if (
                            batch is not None
                            and batch["status"] == "running"
                            and [child["status"] for child in batch["children"]]
                            == ["completed", "running"]
                            and events
                    ):
                        reconciled_event = events[-1]
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(batch)
                self.assertEqual(batch["status"], "running")
                self.assertEqual(
                    [(child["child_id"], child["status"])
                     for child in batch["children"]],
                    [(child_ids[0], "completed"),
                     (child_ids[1], "running")],
                )
                self.assertIsNotNone(reconciled_event)
                self.assertEqual(
                    {
                        "batch_id": reconciled_event["batch_id"],
                        "status": reconciled_event["status"],
                        "children": [
                            (child["child_id"], child["status"])
                            for child in reconciled_event["children"]
                        ],
                        "recovery_scope": reconciled_event["recovery_scope"],
                        "session_id": reconciled_event["session_id"],
                    },
                    {
                        "batch_id": started["batch_id"],
                        "status": "running",
                        "children": [
                            (child_ids[0], "completed"),
                            (child_ids[1], "running"),
                        ],
                        "recovery_scope": "metadata_discovery_only",
                        "session_id": session.session_id,
                    },
                )
                serialized = json.dumps(reconciled_event, ensure_ascii=False)
                for secret in (
                        "PROMPT_SECRET", "SUMMARY_SECRET", "TOOL_OUTPUT_SECRET",
                        "TOKEN_SECRET", "CHILD_RUN_SECRET", '"run_id":',
                ):
                    self.assertNotIn(secret, serialized)

                bridge.futures[1].done_state = True
                deadline = time.monotonic() + 1.0
                batch = session.store.get_engineer_batch(started["batch_id"])
                while (time.monotonic() < deadline
                       and (batch is None or batch["status"] != "completed")):
                    time.sleep(0.01)
                    batch = session.store.get_engineer_batch(started["batch_id"])
                self.assertIsNotNone(batch)
                self.assertEqual(batch["status"], "completed")
                self.assertEqual(
                    [(child["child_id"], child["status"])
                     for child in batch["children"]],
                    [(child_ids[0], "completed"),
                     (child_ids[1], "completed")],
                )
                self.assertEqual(bridge.result_calls.count(child_ids[0]), 1)
                self.assertEqual(bridge.result_calls.count(child_ids[1]), 1)
            finally:
                session.close()

    def test_engineer_batch_monitor_retries_parent_verification_after_batch_terminal(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-monitor-parent-verifier", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _AutoReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                with patch.object(session, "_finalize_verified_engineer_goal",
                                  return_value=True) as finalize:
                    started = session.goal_action({
                        "action": "start_engineer_batch",
                        "proposal_id": proposal["proposal_id"],
                        "bundle_set_hash": proposal["bundle_set_hash"],
                        "task_ids": [bundle.engineer_envelope.task_id],
                    })
                    self.assertTrue(started["ok"])
                    bridge.futures[0].done_state = True
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline and not finalize.called:
                        time.sleep(0.01)
                    self.assertTrue(finalize.called)
            finally:
                session.close()

    def test_engineer_batch_monitor_uses_observed_terminal_status_over_stale_snapshot(self):
        """桥接 result 已给出失败终态时，不得被旧 snapshot 降级为待对账。"""
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-monitor-stale", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _AutoReconcileBridge(result_status="failed")
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                bridge.futures[0].done_state = True

                with patch.object(
                        session, "_promote_engineer_terminal_markers",
                        wraps=session._promote_engineer_terminal_markers) as promote:
                    with patch.object(
                            bridge, "snapshot",
                            return_value=[{
                                "child_id": child_id,
                                "status": "needs_reconciliation",
                            }]):
                        deadline = time.monotonic() + 1.0
                        batch = None
                        while time.monotonic() < deadline:
                            batch = session.store.get_engineer_batch(started["batch_id"])
                            if (batch is not None
                                    and batch["children"][0]["status"] == "failed"):
                                break
                            time.sleep(0.01)
                self.assertGreaterEqual(promote.call_count, 1)
                self.assertIsNotNone(batch)
                self.assertEqual(batch["status"], "failed")
                self.assertEqual(batch["children"][0]["status"], "failed")
            finally:
                session.close()

    def test_engineer_batch_monitor_survives_parent_goal_idle(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                bridge = _ReconcileBridge(parent_run_id="parent-run")
                session.subagent_bridge = bridge
                session.busy = False
                session.active_run_id = ""
                self.assertTrue(
                    session._engineer_batch_monitor_ready("parent-run", bridge))
            finally:
                session.close()

    def test_engineer_batch_monitor_retries_failed_reconcile_without_reconsuming_result(self):
        """单 bundle、单 done child：对账失败须重试，result 只能消费一次。"""
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-monitor-retry", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _AutoReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                original_reconcile = session.store.reconcile_engineer_batch
                reconcile_failures = 0

                def flaky_reconcile(*args, **kwargs):
                    nonlocal reconcile_failures
                    reconcile_failures += 1
                    if reconcile_failures == 1:
                        raise RuntimeError("temporary reconciliation failure")
                    return original_reconcile(*args, **kwargs)

                with patch.object(
                        session.store, "reconcile_engineer_batch",
                        side_effect=flaky_reconcile) as reconcile_engineer_batch:
                    bridge.futures[0].done_state = True
                    deadline = time.monotonic() + 1.0
                    batch = None
                    while time.monotonic() < deadline:
                        batch = session.store.get_engineer_batch(
                            started["batch_id"])
                        if batch is not None and batch["status"] == "completed":
                            break
                        time.sleep(0.01)
                    self.assertIsNotNone(batch)
                    self.assertEqual(batch["status"], "completed")
                    self.assertGreaterEqual(
                        reconcile_engineer_batch.call_count, 2)
                    self.assertEqual(bridge.result_calls, [child_id])
                    child = next(item for item in batch["children"]
                                 if item["child_id"] == child_id)
                    self.assertEqual(child["status"], "completed")
            finally:
                session.close()

    def test_engineer_batch_monitor_skips_result_only_bridge_without_consuming_receipt(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-monitor-result-only", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _AutoReconcileBridge()
                bridge.snapshot = None
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                bridge.futures[0].done_state = True

                time.sleep(0.2)

                self.assertEqual(bridge.result_calls, [])
                batch = session.store.get_engineer_batch(started["batch_id"])
                self.assertIsNotNone(batch)
                self.assertEqual(batch["status"], "running")
                self.assertFalse(any(
                    event.get("kind") == "engineer_batch_reconciled"
                    and event.get("batch_id") == started["batch_id"]
                    for event in session.hub.snapshot()))
            finally:
                session.close()

    def test_engineer_batch_monitor_stops_on_needs_reconciliation_receipt(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-monitor-reconcile", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _AutoReconcileBridge(
                    result_status="needs_reconciliation")
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                bridge.futures[0].done_state = True

                deadline = time.monotonic() + 1.0
                batch = session.store.get_engineer_batch(started["batch_id"])
                while (time.monotonic() < deadline
                       and (batch is None
                            or batch["status"] != "recovery_required")):
                    time.sleep(0.01)
                    batch = session.store.get_engineer_batch(started["batch_id"])
                self.assertIsNotNone(batch)
                self.assertEqual(batch["status"], "recovery_required")
                self.assertEqual(
                    batch["children"][0]["status"], "needs_reconciliation")
                self.assertEqual(
                    bridge.snapshot(), [{
                        "child_id": child_id,
                        "status": "needs_reconciliation",
                    }])
                self.assertEqual(bridge.result_calls, [child_id])
                time.sleep(0.2)
                self.assertEqual(bridge.result_calls, [child_id])
                self.assertTrue(any(
                    event.get("kind") == "engineer_batch_reconciled"
                    and event.get("batch_id") == started["batch_id"]
                    and event.get("status") == "recovery_required"
                    for event in session.hub.snapshot()))
            finally:
                session.close()

    def test_engineer_batch_monitor_rejects_stale_completed_snapshot_for_reconciliation(self):
        """result 的对账状态优先于旧 snapshot，且不得伪造成功回执。"""
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-monitor-stale-reconcile", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _AutoReconcileBridge(
                    result_status="needs_reconciliation")
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                bridge.futures[0].done_state = True

                with patch.object(
                        bridge, "snapshot",
                        return_value=[{
                            "child_id": child_id,
                            "status": "completed",
                        }]):
                    deadline = time.monotonic() + 1.0
                    batch = None
                    while time.monotonic() < deadline:
                        batch = session.store.get_engineer_batch(
                            started["batch_id"])
                        if (batch is not None
                                and batch["status"] == "recovery_required"):
                            break
                        time.sleep(0.01)
                self.assertIsNotNone(batch)
                self.assertEqual(batch["status"], "recovery_required")
                child = batch["children"][0]
                self.assertEqual(child["status"], "needs_reconciliation")
                self.assertNotIn("receipt_hash", child)
                self.assertNotIn("receipt_authority", child)
            finally:
                session.close()

    def test_reconcile_engineer_batch_projects_snapshot_and_publishes_safe_event(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-reconcile", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "completed",
                    "task": "PROMPT_SECRET",
                    "summary": "SUMMARY_SECRET",
                    "tool_output": "TOOL_OUTPUT_SECRET",
                    "credential": "TOKEN_SECRET",
                    "run_id": "CHILD_RUN_SECRET",
                    "usage": {"tokens": 99},
                }]
                rejected = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                    "children": [{"child_id": child_id, "status": "failed"}],
                })
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"],
                                 "invalid_batch_reconcile_request")
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["recovery_scope"], "metadata_discovery_only")
                self.assertNotIn("classification", result)
                self.assertNotIn("error_code", result)
                batch = next(item for item in result["engineer_batches"]
                             if item["batch_id"] == started["batch_id"])
                self.assertEqual(batch["status"], "completed")
                self.assertEqual(batch["children"][0]["status"], "completed")
                event = next(item for item in reversed(session.hub.snapshot())
                             if item["kind"] == "engineer_batch_reconciled")
                self.assertIn("engineer_batch_reconciled", GOAL_EVENT_KINDS)
                self.assertEqual(event["batch_id"], started["batch_id"])
                self.assertEqual(event["batch"]["status"], "completed")
                self.assertEqual(event["status"], "completed")
                self.assertEqual(event["children"], event["batch"]["children"])
                self.assertNotIn("classification", event)
                self.assertNotIn("error_code", event)
                serialized = json.dumps(event, ensure_ascii=False)
                for secret in (
                        "PROMPT_SECRET", "SUMMARY_SECRET", "TOOL_OUTPUT_SECRET",
                        "TOKEN_SECRET", "CHILD_RUN_SECRET", '"run_id":',
                ):
                    self.assertNotIn(secret, serialized)
            finally:
                session.close()

    def test_reconcile_engineer_batch_projects_budget_exhaustion_without_unknown_error(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle("batch-budget-first", profile,
                                 step_id="step-budget-a", intent_id="intent-budget-a",
                                 path="workspace/a.txt")
            second = self._bundle("batch-budget-second", profile,
                                  step_id="step-budget-b", intent_id="intent-budget-b",
                                  path="workspace/b.txt")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_ids = [child["child_id"] for child in started["children"]]
                bridge.snapshot_records = [
                    {"child_id": child_id, "status": "budget_exceeded"}
                    for child_id in child_ids
                ]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["classification"], "BUDGET_EXCEEDED")
                self.assertEqual(result["error_code"], "budget_exceeded")
                batch = next(item for item in result["engineer_batches"]
                             if item["batch_id"] == started["batch_id"])
                self.assertEqual(batch["status"], "failed")
                self.assertEqual(
                    [child["status"] for child in batch["children"]],
                    ["failed", "failed"],
                )
                self.assertNotIn("grade", batch["children"][0])
            finally:
                session.close()

    def test_reconcile_engineer_batch_projects_safe_failures_to_parent_goal(self):
        cases = (
            ("MODEL_REFUSAL", "unknown", "paused", "safety",
             "report_refusal", "running"),
            ("PROVIDER_CONTENT_FILTER", "unknown", "paused", "safety",
             "report_provider_filter", "running"),
            ("INCOMPLETE_REASONING", "unknown", "paused", "incomplete",
             "review_or_retry", "running"),
            ("MISSING_AUTHORIZATION", "unknown", "paused", "authorization",
             "request_authorization", "running"),
            ("AMBIGUOUS_REQUEST", "unknown", "paused", "clarification",
             "request_clarification", "running"),
            ("CAPABILITY_GAP", "unknown", "paused", "capability",
             "resolve_capability_gap", "running"),
            ("PROVIDER_CAPACITY", "rate_limit", "paused",
             "provider_capacity", "wait_for_provider_capacity", "running"),
            ("TRANSPORT_ERROR", "connection", "failed", "error",
             "recover", "failed"),
            ("FORMAT_ERROR", "protocol", "failed", "error",
             "recover", "failed"),
            ("UNKNOWN_ERROR", "unknown", "failed", "error",
             "recover", "failed"),
        )
        for (classification, error_code, status, phase, next_action,
             task_status) in cases:
            with self.subTest(classification=classification):
                with TemporaryDirectory() as tmp:
                    fixture = self._parent_goal_projection_fixture(
                        tmp, task_id=f"task-{classification.lower()}")
                    (session, _bundle, bridge, _proposal, batch_id,
                     parent_task_id, child_id) = fixture
                    try:
                        bridge.snapshot_records = [{
                            "child_id": child_id,
                            "status": "failed",
                            "classification": classification,
                            "error_code": error_code,
                            "error": "ERROR_SECRET",
                            "credential": "TOKEN_SECRET",
                        }]
                        result = session.goal_action({
                            "action": "reconcile_engineer_batch",
                            "batch_id": batch_id,
                        })
                        self.assertTrue(result["ok"])
                        self.assertEqual(
                            result["classification"], classification)
                        self._assert_parent_goal_failure_projection(
                            session, parent_task_id,
                            status=status, phase=phase,
                            next_action=next_action,
                            classification=classification,
                            task_status=task_status,
                        )
                        public = json.dumps(
                            {"result": result, "goal": session.goal_snapshot()},
                            ensure_ascii=False)
                        self.assertNotIn("ERROR_SECRET", public)
                        self.assertNotIn("TOKEN_SECRET", public)
                    finally:
                        session.close()

    def test_reconcile_engineer_batch_projects_blocked_safety_classifications(self):
        cases = (
            ("MODEL_REFUSAL", "report_refusal"),
            ("PROVIDER_CONTENT_FILTER", "report_provider_filter"),
        )
        for classification, next_action in cases:
            with self.subTest(classification=classification):
                with TemporaryDirectory() as tmp:
                    fixture = self._parent_goal_projection_fixture(
                        tmp, task_id=f"task-blocked-{classification.lower()}")
                    (session, _bundle, bridge, _proposal, batch_id,
                     parent_task_id, child_id) = fixture
                    try:
                        bridge.snapshot_records = [{
                            "child_id": child_id,
                            "status": "blocked",
                            "classification": classification,
                            "error_code": "unknown",
                            "summary": "ERROR_SECRET",
                        }]
                        result = session.goal_action({
                            "action": "reconcile_engineer_batch",
                            "batch_id": batch_id,
                        })
                        self.assertTrue(result["ok"])
                        self.assertEqual(result["classification"], classification)
                        batch = session.store.get_engineer_batch(batch_id)
                        self.assertEqual(batch["status"], "failed")
                        self.assertEqual(batch["children"][0]["status"], "failed")
                        self._assert_parent_goal_failure_projection(
                            session, parent_task_id,
                            status="paused", phase="safety",
                            next_action=next_action,
                            classification=classification,
                            task_status="running",
                        )
                        public = json.dumps(
                            {"result": result, "goal": session.goal_snapshot()},
                            ensure_ascii=False)
                        self.assertNotIn("ERROR_SECRET", public)
                    finally:
                        session.close()

    def test_goal_recover_projects_terminal_marker_safety_classification(self):
        cases = (
            ("MODEL_REFUSAL", "report_refusal"),
            ("PROVIDER_CONTENT_FILTER", "report_provider_filter"),
        )
        for classification, next_action in cases:
            with self.subTest(classification=classification), TemporaryDirectory() as tmp:
                fixture = self._parent_goal_projection_fixture(
                    tmp, task_id=f"task-marker-{classification.lower()}")
                (session, bundle, _bridge, _proposal, batch_id,
                 parent_task_id, child_id) = fixture
                try:
                    runtime = _EngineerTerminalMarkerRuntime(
                        SimpleNamespace(run=lambda: SimpleNamespace(
                            status="blocked", run_id="child-run",
                            error_kind=classification,
                            error="REFUSAL_SECRET",
                        )),
                        SimpleNamespace(evidence_refs=set()),
                        {
                            "store_path": str(session.store.path),
                            "session_id": session.session_id,
                            "batch_id": batch_id,
                            "child_id": child_id,
                        },
                        bundle.engineer_envelope,
                        tmp,
                    )
                    runtime.run()
                finally:
                    session.close()

                reopened = ChatSession(
                    Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                    goal_contract_bundle=bundle,
                )
                try:
                    with patch.object(
                        reopened, "recover_session",
                        side_effect=AssertionError("safety pause must stop recovery"),
                    ), patch.object(
                        reopened, "_start_durable_goal",
                        side_effect=AssertionError("safety pause must not restart runner"),
                    ):
                        result = reopened.goal_action({
                            "action": "recover", "owner": "marker-recovery",
                        })
                    self.assertTrue(result["ok"], result)
                    self.assertFalse(result.get("resumed", False))
                    self.assertEqual(
                        result["recovery"]["status"], "paused")
                    self._assert_parent_goal_failure_projection(
                        reopened, parent_task_id,
                        status="paused", phase="safety",
                        next_action=next_action,
                        classification=classification,
                        task_status="running",
                    )
                    batch = reopened.store.get_engineer_batch(batch_id)
                    self.assertEqual(batch["status"], "failed")
                    self.assertEqual(
                        batch["outcome"]["classification"], classification)
                    self.assertEqual(
                        batch["outcome"]["parent_projection"], "applied")
                    self.assertEqual(
                        batch["children"][0]["status"], "failed")
                    public = json.dumps(
                        {"result": result, "goal": reopened.goal_snapshot(),
                         "batch": batch}, ensure_ascii=False)
                    self.assertNotIn("REFUSAL_SECRET", public)
                finally:
                    reopened.close()

    def test_goal_recover_aggregates_staggered_marker_safety_classification(self):
        cases = (
            ("failure_first", "MODEL_REFUSAL", "report_refusal"),
            ("completed_first", "MODEL_REFUSAL", "report_refusal"),
            ("failure_first", "PROVIDER_CONTENT_FILTER",
             "report_provider_filter"),
            ("completed_first", "PROVIDER_CONTENT_FILTER",
             "report_provider_filter"),
        )
        for order, classification, next_action in cases:
            with self.subTest(
                    order=order, classification=classification
            ), TemporaryDirectory() as tmp:
                fixture = self._two_child_parent_goal_fixture(
                    tmp, task_id=f"task-stagger-{order}-"
                                  f"{classification.lower()}")
                (session, bundles, batch_id, child_by_task,
                 parent_task_id) = fixture
                first, second = bundles
                failing_child = child_by_task[
                    first.engineer_envelope.task_id]
                completed_child = child_by_task[
                    second.engineer_envelope.task_id]

                def record_failure():
                    session.store.record_engineer_terminal_marker(
                        session.session_id, batch_id, failing_child,
                        first.engineer_envelope.task_id,
                        first.engineer_envelope.generation,
                        first.envelope_hash, "failed", "child-run-failed",
                        [], False, classification,
                    )

                def record_completed():
                    session.store.record_engineer_terminal_marker(
                        session.session_id, batch_id, completed_child,
                        second.engineer_envelope.task_id,
                        second.engineer_envelope.generation,
                        second.envelope_hash, "completed",
                        "child-run-completed", ["tool_success"], False, "",
                    )

                try:
                    first_marker, second_marker = (
                        (record_failure, record_completed)
                        if order == "failure_first"
                        else (record_completed, record_failure))
                    first_marker()
                    session._promote_engineer_terminal_markers()
                    batch = session.store.get_engineer_batch(batch_id)
                    self.assertEqual(batch["status"], "running")
                    self.assertIsNone(batch["outcome"])
                    second_marker()
                finally:
                    session.close()

                reopened = ChatSession(
                    Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                )
                try:
                    with patch.object(
                        reopened, "recover_session",
                        side_effect=AssertionError(
                            "safety pause must stop recovery"),
                    ), patch.object(
                        reopened, "_start_durable_goal",
                        side_effect=AssertionError(
                            "safety pause must not restart runner"),
                    ):
                        result = reopened.goal_action({
                            "action": "recover",
                            "owner": "staggered-marker-recovery",
                        })
                    self.assertTrue(result["ok"], result)
                    self.assertFalse(result.get("resumed", False))
                    self.assertEqual(
                        result["recovery"]["status"], "paused")
                    self._assert_parent_goal_failure_projection(
                        reopened, parent_task_id,
                        status="paused", phase="safety",
                        next_action=next_action,
                        classification=classification,
                        task_status="running",
                    )
                    batch = reopened.store.get_engineer_batch(batch_id)
                    self.assertEqual(batch["status"], "failed")
                    self.assertEqual(
                        batch["outcome"]["classification"], classification)
                    self.assertEqual(
                        batch["outcome"]["parent_projection"], "applied")
                    statuses = {
                        child["child_id"]: child["status"]
                        for child in batch["children"]
                    }
                    self.assertEqual(statuses[failing_child], "failed")
                    self.assertEqual(statuses[completed_child], "completed")
                finally:
                    reopened.close()

    def test_terminal_marker_promotion_aggregates_all_failed_children(self):
        with TemporaryDirectory() as tmp:
            fixture = self._two_child_parent_goal_fixture(
                tmp, task_id="task-priority-multi")
            (session, bundles, batch_id, child_by_task,
             _parent_task_id) = fixture
            first, second = bundles
            try:
                first_child = child_by_task[first.engineer_envelope.task_id]
                second_child = child_by_task[second.engineer_envelope.task_id]
                session.store.record_engineer_terminal_marker(
                    session.session_id, batch_id, first_child,
                    first.engineer_envelope.task_id,
                    first.engineer_envelope.generation,
                    first.envelope_hash, "failed", "child-run-provider",
                    [], False, "PROVIDER_CONTENT_FILTER",
                )
                session._promote_engineer_terminal_markers()
                batch = session.store.get_engineer_batch(batch_id)
                self.assertEqual(batch["status"], "running")
                self.assertIsNone(batch["outcome"])
                session.store.record_engineer_terminal_marker(
                    session.session_id, batch_id, second_child,
                    second.engineer_envelope.task_id,
                    second.engineer_envelope.generation,
                    second.envelope_hash, "failed", "child-run-refusal",
                    [], False, "MODEL_REFUSAL",
                )
                session._promote_engineer_terminal_markers()
                batch = session.store.get_engineer_batch(batch_id)
                self.assertEqual(batch["status"], "failed")
                self.assertEqual(
                    batch["outcome"]["classification"],
                    "PROVIDER_CONTENT_FILTER")
                self.assertEqual(
                    batch["outcome"]["classifications"],
                    ["MODEL_REFUSAL", "PROVIDER_CONTENT_FILTER"])
                self.assertEqual(
                    batch["outcome"]["parent_projection"], "pending")
            finally:
                session.close()

    def test_terminal_failed_batch_backfills_outcome_without_reopening(self):
        with TemporaryDirectory() as tmp:
            fixture = self._two_child_parent_goal_fixture(
                tmp, task_id="task-legacy-outcome")
            (session, bundles, batch_id, child_by_task,
             _parent_task_id) = fixture
            first, _second = bundles
            try:
                batch = session.store.get_engineer_batch(batch_id)
                terminal_children = [
                    {**child, "status": "failed"}
                    for child in batch["children"]
                ]
                session.store.update_engineer_batch(
                    session.session_id, batch_id, "failed",
                    children=terminal_children, expected_status="running",
                )
                legacy = session.store.get_engineer_batch(batch_id)
                self.assertEqual(legacy["status"], "failed")
                self.assertIsNone(legacy["outcome"])
                child_id = child_by_task[first.engineer_envelope.task_id]
                session.store.record_engineer_terminal_marker(
                    session.session_id, batch_id, child_id,
                    first.engineer_envelope.task_id,
                    first.engineer_envelope.generation,
                    first.envelope_hash, "failed", "child-run-legacy",
                    [], False, "MODEL_REFUSAL",
                )
                session._promote_engineer_terminal_markers()
                enriched = session.store.get_engineer_batch(batch_id)
                self.assertEqual(enriched["status"], "failed")
                self.assertEqual(
                    enriched["outcome"]["classification"], "MODEL_REFUSAL")
                self.assertEqual(
                    enriched["outcome"]["parent_projection"], "pending")
                self.assertEqual(enriched["children"], legacy["children"])
                session._promote_engineer_terminal_markers()
                self.assertEqual(
                    session.store.get_engineer_batch(batch_id)["outcome"],
                    enriched["outcome"])
            finally:
                session.close()

    def test_goal_recover_keeps_unclassified_blocked_marker_in_reconciliation(self):
        with TemporaryDirectory() as tmp:
            fixture = self._parent_goal_projection_fixture(
                tmp, task_id="task-marker-unclassified")
            (session, bundle, _bridge, _proposal, batch_id,
             _parent_task_id, child_id) = fixture
            try:
                session.store.record_engineer_terminal_marker(
                    session.session_id, batch_id, child_id,
                    bundle.engineer_envelope.task_id,
                    bundle.engineer_envelope.generation,
                    bundle.envelope_hash, "failed", "child-run",
                    [], True, "evidence_incomplete",
                )
            finally:
                session.close()

            reopened = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                goal_contract_bundle=bundle,
            )
            try:
                result = reopened.goal_action({
                    "action": "recover", "owner": "marker-recovery",
                })
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error_code"], "engineer_batch_recovery_required")
                batch = reopened.store.get_engineer_batch(batch_id)
                self.assertEqual(batch["status"], "recovery_required")
                self.assertEqual(
                    batch["children"][0]["status"], "needs_reconciliation")
                self.assertNotIn("classification", batch["outcome"] or {})
            finally:
                reopened.close()

    def test_reconcile_engineer_batch_keeps_unclassified_blocked_for_recovery(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             _parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-blocked-unclassified")
            try:
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "blocked",
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertTrue(result["ok"])
                self.assertNotIn("classification", result)
                batch = session.store.get_engineer_batch(batch_id)
                self.assertEqual(batch["status"], "recovery_required")
                self.assertEqual(
                    batch["children"][0]["status"], "needs_reconciliation")
            finally:
                session.close()

    def test_reconcile_engineer_batch_projects_budget_exhaustion_to_parent_goal(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-budget-parent")
            try:
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "budget_exceeded",
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["classification"], "BUDGET_EXCEEDED")
                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="budget_exhausted", phase="budget",
                    next_action="revise_budget",
                    classification="BUDGET_EXCEEDED",
                    task_status="failed",
                )
            finally:
                session.close()

    def test_reconcile_engineer_batch_does_not_overwrite_stale_parent_projection(self):
        cases = (
            "completed", "cancelled", "goal_id", "contract_hash",
            "task_generation",
        )
        for mutation in cases:
            with self.subTest(mutation=mutation):
                with TemporaryDirectory() as tmp:
                    fixture = self._parent_goal_projection_fixture(
                        tmp, task_id=f"task-stale-{mutation}")
                    (session, _bundle, bridge, _proposal, batch_id,
                     parent_task_id, child_id) = fixture
                    try:
                        if mutation in {"completed", "cancelled"}:
                            self._persist_parent_goal_projection(
                                session, _bundle,
                                status=mutation,
                                phase="done" if mutation == "completed"
                                else "stopped",
                                next_action="" if mutation == "completed"
                                else "resume",
                                reason="sealed-parent",
                            )
                            with session.lock:
                                session.busy = False
                                session.active_run_id = ""
                        elif mutation == "goal_id":
                            with session.lock:
                                session._goal["goal_id"] = "other-goal"
                                self.assertTrue(
                                    session._persist_goal_locked())
                        elif mutation == "contract_hash":
                            with session.lock:
                                session._goal["intent_hash"] = "b" * 64
                                self.assertTrue(
                                    session._persist_goal_locked())
                        else:
                            with session.lock:
                                session._goal["task_generation"] = 2
                                self.assertTrue(
                                    session._persist_goal_locked())
                        before = self._parent_goal_projection_snapshot(
                            session, parent_task_id)
                        bridge.snapshot_records = [{
                            "child_id": child_id,
                            "status": "failed",
                            "classification": "MODEL_REFUSAL",
                            "error_code": "unknown",
                        }]
                        result = session.goal_action({
                            "action": "reconcile_engineer_batch",
                            "batch_id": batch_id,
                        })
                        self.assertTrue(result["ok"])
                        self.assertEqual(
                            result["classification"], "MODEL_REFUSAL")
                        after = self._parent_goal_projection_snapshot(
                            session, parent_task_id)
                        self.assertEqual(after, before)
                    finally:
                        session.close()

    def test_reconcile_engineer_batch_defers_failure_until_parent_run_ends(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-active-parent", busy=True,
                parent_status="running", parent_phase="run",
                parent_next_action="await_model")
            try:
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "PROVIDER_CONTENT_FILTER",
                    "error_code": "unknown",
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertTrue(result["ok"])
                self.assertEqual(
                    result["classification"], "PROVIDER_CONTENT_FILTER")
                self.assertEqual(
                    self._parent_goal_projection_snapshot(
                        session, parent_task_id),
                    before,
                )

                with session.lock:
                    session.busy = False
                    session.active_run_id = ""
                self._persist_parent_goal_projection(
                    session, _bundle,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_reconcile")
                self.assertEqual(
                    session._flush_engineer_batch_failure_projections(
                        parent_run_id="parent-run"),
                    1,
                )

                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="paused", phase="safety",
                    next_action="report_provider_filter",
                    classification="PROVIDER_CONTENT_FILTER",
                    task_status="running",
                )
            finally:
                session.close()

    def test_auto_reconcile_flushes_failure_only_after_parent_run_ends(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-auto-active-parent", busy=True,
                parent_status="running", parent_phase="run",
                parent_next_action="await_model")
            try:
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]

                session._auto_reconcile_engineer_batches("parent-run")

                stored = session.store.get_engineer_batch(batch_id)
                self.assertEqual(stored["status"], "failed")
                self.assertEqual(
                    self._parent_goal_projection_snapshot(
                        session, parent_task_id),
                    before,
                )

                with session.lock:
                    session.busy = False
                    session.active_run_id = ""
                self._persist_parent_goal_projection(
                    session, _bundle,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_reconcile")
                applied = session._flush_engineer_batch_failure_projections(
                    "parent-run")

                self.assertEqual(applied, 1)
                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="paused", phase="safety",
                    next_action="report_refusal",
                    classification="MODEL_REFUSAL",
                    task_status="running",
                )
            finally:
                session.close()

    def test_reconcile_defers_failure_while_goal_status_is_running(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-running-status-parent", busy=False,
                parent_status="running", parent_phase="run",
                parent_next_action="await_model")
            try:
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "TRANSPORT_ERROR",
                    "error_code": "connection",
                }]

                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })

                self.assertTrue(result["ok"])
                self.assertEqual(
                    self._parent_goal_projection_snapshot(
                        session, parent_task_id),
                    before,
                )
                self.assertEqual(
                    session._flush_engineer_batch_failure_projections(
                        "parent-run"),
                    0,
                )
                self.assertEqual(
                    self._parent_goal_projection_snapshot(
                        session, parent_task_id),
                    before,
                )
                self._persist_parent_goal_projection(
                    session, _bundle,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_reconcile")
                self.assertEqual(
                    session._flush_engineer_batch_failure_projections(
                        "parent-run"),
                    1,
                )
                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="failed", phase="error", next_action="recover",
                    classification="TRANSPORT_ERROR", task_status="failed",
                )
            finally:
                session.close()

    def test_failed_batch_projection_replays_after_process_restart(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-restart-projection", busy=True,
                parent_status="running", parent_phase="run",
                parent_next_action="await_model")
            bridge.snapshot_records = [{
                "child_id": child_id,
                "status": "failed",
                "classification": "MODEL_REFUSAL",
                "error_code": "unknown",
            }]
            result = session.goal_action({
                "action": "reconcile_engineer_batch",
                "batch_id": batch_id,
            })
            self.assertEqual(result["parent_projection_status"], "deferred")
            pending = session.store.get_engineer_batch(batch_id)
            self.assertEqual(
                pending["outcome"]["parent_projection"], "pending")
            before = session.store.get_goal_snapshot(parent_task_id)
            session.close()

            restarted = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                replay = restarted.store.get_engineer_batch(batch_id)
                self.assertEqual(
                    replay["outcome"]["parent_projection"], "applied")
                self._assert_parent_goal_failure_projection(
                    restarted, parent_task_id,
                    status="paused", phase="safety",
                    next_action="report_refusal",
                    classification="MODEL_REFUSAL",
                    task_status="running",
                )
                after = restarted.store.get_goal_snapshot(parent_task_id)
                self.assertEqual(
                    after["revision"], before["revision"] + 1)
            finally:
                restarted.close()

    def test_failed_batch_projection_repairs_after_sqlite_commit_before_files(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-sqlite-before-files")
            try:
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]
                with patch.object(
                        session,
                        "_write_parent_failure_projection_locked",
                        return_value=False):
                    result = session.goal_action({
                        "action": "reconcile_engineer_batch",
                        "batch_id": batch_id,
                    })
                self.assertEqual(
                    result["parent_projection_status"], "failed")
                stored = session.store.get_engineer_batch(batch_id)
                self.assertEqual(
                    stored["outcome"]["parent_projection"], "pending")
                committed = session.store.get_goal_snapshot(parent_task_id)
                self.assertEqual(
                    committed["state"]["failure_classification"],
                    "MODEL_REFUSAL",
                )
                self.assertEqual(
                    committed["revision"],
                    before["snapshot"]["revision"] + 1,
                )
                self.assertEqual(
                    json.loads((session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8")),
                    before["durable"],
                )
                self.assertEqual(
                    self._flush_for_test(session, "parent-run"),
                    1,
                )
                self.assertEqual(
                    session.store.get_goal_snapshot(parent_task_id)["revision"],
                    committed["revision"],
                )
                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="paused", phase="safety",
                    next_action="report_refusal",
                    classification="MODEL_REFUSAL",
                    task_status="running",
                )
            finally:
                session.close()

    def test_failed_batch_projection_repairs_after_state_projection_write_failure(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-state-file-write-failure")
            try:
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]
                with patch(
                        "harness.tools.web_chat.server."
                        "GoalController._replace_state_projection",
                        side_effect=OSError("state projection write failed")):
                    result = session.goal_action({
                        "action": "reconcile_engineer_batch",
                        "batch_id": batch_id,
                    })
                self.assertEqual(
                    result["parent_projection_status"], "failed")
                stored = session.store.get_engineer_batch(batch_id)
                self.assertEqual(
                    stored["outcome"]["parent_projection"], "pending")
                committed = session.store.get_goal_snapshot(parent_task_id)
                self.assertEqual(
                    committed["state"]["failure_classification"],
                    "MODEL_REFUSAL",
                )
                self.assertEqual(
                    committed["revision"],
                    before["snapshot"]["revision"] + 1,
                )
                self.assertEqual(
                    json.loads((session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8")),
                    before["durable"],
                )
                self.assertEqual(
                    self._flush_for_test(session, "parent-run"),
                    1,
                )
                self.assertEqual(
                    session.store.get_goal_snapshot(parent_task_id)["revision"],
                    committed["revision"],
                )
                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="paused", phase="safety",
                    next_action="report_refusal",
                    classification="MODEL_REFUSAL",
                    task_status="running",
                )
            finally:
                session.close()

    @staticmethod
    def _flush_for_test(session: ChatSession, parent_run_id: str) -> int:
        return session._flush_engineer_batch_failure_projections(parent_run_id)

    def test_failed_batch_projection_does_not_overwrite_failed_parent_task(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-failed-parent-guard")
            try:
                self.assertTrue(session.store.commit_task_turn(
                    parent_task_id, 1, "failed"))
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertEqual(
                    result["parent_projection_status"], "rejected")
                stored = session.store.get_engineer_batch(batch_id)
                self.assertEqual(
                    stored["outcome"]["parent_projection"], "rejected")
                self.assertEqual(
                    self._parent_goal_projection_snapshot(
                        session, parent_task_id),
                    before,
                )
            finally:
                session.close()

    def test_failed_batch_projection_does_not_reopen_failed_parent_task(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-failed-parent-reopen-guard")
            try:
                snapshot = session.store.get_goal_snapshot(parent_task_id)
                state = GoalState.from_dict(snapshot["state"])
                state.status = "failed"
                state.phase = "error"
                state.next_action = "recover"
                state.failure_classification = "TRANSPORT_ERROR"
                state.reason = "TRANSPORT_ERROR"
                state.revision = int(snapshot["revision"]) + 1
                self.assertTrue(
                    session.store.commit_task_turn_with_goal_snapshot(
                        parent_task_id,
                        int(state.task_generation),
                        "failed",
                        state.checkpoint_ref,
                        state.to_dict(),
                    )
                )
                before = session.store.get_goal_snapshot(parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertEqual(
                    result["parent_projection_status"], "rejected")
                self.assertEqual(
                    session.store.get_goal_snapshot(parent_task_id),
                    before,
                )
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "failed",
                )
            finally:
                session.close()

    def test_failed_batch_projection_respects_budget_exceeded_alias(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-budget-alias-guard")
            try:
                with session.lock:
                    session._goal["status"] = "budget_exceeded"
                    self.assertTrue(session._persist_goal_locked())
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertEqual(
                    result["parent_projection_status"], "rejected")
                self.assertEqual(
                    self._parent_goal_projection_snapshot(
                        session, parent_task_id),
                    before,
                )
            finally:
                session.close()

    def test_failed_batch_projection_defers_on_running_monitor_cleanup(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-running-monitor", busy=False,
                parent_status="running", parent_phase="run",
                parent_next_action="await_model")
            try:
                before = self._parent_goal_projection_snapshot(
                    session, parent_task_id)
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "TRANSPORT_ERROR",
                    "error_code": "connection",
                }]
                self.assertTrue(session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })["ok"])
                finishes = []
                bridge.finish_run = lambda: finishes.append(1)
                with patch(
                        "harness.tools.web_chat.server.time.sleep",
                        return_value=None):
                    session._finish_engineer_batch_parent_if_idle(
                        "parent-run", bridge)
                self.assertEqual(len(finishes), 1)
                self.assertEqual(
                    self._parent_goal_projection_snapshot(
                        session, parent_task_id),
                    before,
                )
                self.assertEqual(
                    session.store.get_engineer_batch(batch_id)["outcome"][
                        "parent_projection"],
                    "pending",
                )
                self._persist_parent_goal_projection(
                    session, _bundle,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_reconcile")
                with patch(
                        "harness.tools.web_chat.server.time.sleep",
                        return_value=None):
                    session._finish_engineer_batch_parent_if_idle(
                        "parent-run", bridge)
                self.assertEqual(len(finishes), 2)
                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="failed", phase="error",
                    next_action="recover",
                    classification="TRANSPORT_ERROR",
                    task_status="failed",
                )
            finally:
                session.close()

    def test_duplicate_failure_reconcile_keeps_first_classification(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-duplicate-projection")
            try:
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]
                first = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertEqual(
                    first["parent_projection_status"], "applied")
                snapshot = session.store.get_goal_snapshot(parent_task_id)
                goal_events = sum(
                    1 for event in session.hub.snapshot()
                    if event.get("kind") == "goal_state")
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "FORMAT_ERROR",
                    "error_code": "protocol",
                }]
                second = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertEqual(second["classification"], "MODEL_REFUSAL")
                self.assertEqual(
                    second["parent_projection_status"], "applied")
                stored = session.store.get_engineer_batch(batch_id)
                self.assertEqual(
                    stored["outcome"]["classification"], "MODEL_REFUSAL")
                self.assertEqual(
                    stored["outcome"]["parent_projection"], "applied")
                after = session.store.get_goal_snapshot(parent_task_id)
                self.assertEqual(
                    after["revision"], snapshot["revision"])
                self.assertEqual(
                    sum(
                        1 for event in session.hub.snapshot()
                        if event.get("kind") == "goal_state"),
                    goal_events,
                )
            finally:
                session.close()

    def test_failed_batch_projection_uses_highest_child_priority(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle(
                "task-priority-a", profile, intent_id="intent-priority-a",
                step_id="step-priority-a", path="workspace/a.txt")
            second = self._bundle(
                "task-priority-b", profile, intent_id="intent-priority-b",
                step_id="step-priority-b", path="workspace/b.txt")
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _ReconcileBridge()
                bridge.finish_run = lambda: None
                with patch.object(session, "_start_engineer_batch_monitor"):
                    with session.lock:
                        session.subagent_bridge = bridge
                        session.busy = True
                        session.active_run_id = "parent-run"
                    started = session.goal_action({
                        "action": "start_engineer_batch",
                        "proposal_id": proposal["proposal_id"],
                        "bundle_set_hash": proposal["bundle_set_hash"],
                        "task_ids": [
                            first.engineer_envelope.task_id,
                            second.engineer_envelope.task_id,
                        ],
                    })
                    self.assertTrue(started["ok"])
                child_ids = [
                    child["child_id"] for child in started["children"]]
                parent_task_id = self._persist_parent_goal_projection(
                    session, first,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_engineer_batch")
                with session.lock:
                    session.busy = False
                    session.active_run_id = ""
                bridge.snapshot_records = [
                    {
                        "child_id": child_ids[0],
                        "status": "failed",
                        "classification": "TRANSPORT_ERROR",
                        "error_code": "connection",
                    },
                    {
                        "child_id": child_ids[1],
                        "status": "budget_exceeded",
                    },
                ]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                self.assertEqual(result["classification"], "BUDGET_EXCEEDED")
                self.assertEqual(
                    result["classifications"],
                    ["BUDGET_EXCEEDED", "TRANSPORT_ERROR"],
                )
                stored = session.store.get_engineer_batch(
                    started["batch_id"])
                self.assertEqual(
                    stored["outcome"]["classifications"],
                    ["BUDGET_EXCEEDED", "TRANSPORT_ERROR"],
                )
                self._assert_parent_goal_failure_projection(
                    session, parent_task_id,
                    status="budget_exhausted", phase="budget",
                    next_action="revise_budget",
                    classification="BUDGET_EXCEEDED",
                    task_status="failed",
                )
            finally:
                session.close()

    def test_failed_batch_merge_is_order_independent(self):
        observations = []
        for first_classification, second_classification in (
                ("TRANSPORT_ERROR", "MODEL_REFUSAL"),
                ("MODEL_REFUSAL", "TRANSPORT_ERROR")):
            with self.subTest(
                    first=first_classification,
                    second=second_classification):
                with TemporaryDirectory() as tmp:
                    (session, _bundle, bridge, _proposal,
                     first_batch, second_batch,
                     parent_task_id) = (
                        self._two_batch_goal_projection_fixture(
                            tmp, task_id=(
                                f"task-order-{first_classification.lower()}")))
                    try:
                        error_codes = {
                            "TRANSPORT_ERROR": "connection",
                            "MODEL_REFUSAL": "unknown",
                        }
                        bridge.snapshot_records = [
                            {
                                "child_id": first_batch[1],
                                "status": "failed",
                                "classification": first_classification,
                                "error_code": error_codes[
                                    first_classification],
                            },
                            {
                                "child_id": second_batch[1],
                                "status": "failed",
                                "classification": second_classification,
                                "error_code": error_codes[
                                    second_classification],
                            },
                        ]
                        first_result = session.goal_action({
                            "action": "reconcile_engineer_batch",
                            "batch_id": first_batch[0],
                        })
                        self.assertEqual(
                            first_result["parent_projection_status"],
                            "deferred",
                        )
                        second_result = session.goal_action({
                            "action": "reconcile_engineer_batch",
                            "batch_id": second_batch[0],
                        })
                        self.assertTrue(second_result["ok"])
                        self.assertEqual(
                            session._flush_engineer_batch_failure_projections(
                                "parent-run"),
                            1,
                        )
                        snapshot = session.store.get_goal_snapshot(
                            parent_task_id)
                        state = GoalState.from_dict(snapshot["state"])
                        task = session.store.get_task(parent_task_id)
                        observations.append((
                            state.status,
                            state.phase,
                            state.next_action,
                            state.failure_classification,
                            task["status"],
                        ))
                    finally:
                        session.close()
        self.assertEqual(observations[0], observations[1])
        self.assertEqual(
            observations[0],
            ("paused", "safety", "report_refusal",
             "MODEL_REFUSAL", "running"),
        )

    def test_cross_session_failure_projection_is_strictly_idempotent(self):
        with TemporaryDirectory() as tmp:
            (session, _bundle, bridge, _proposal, batch_id,
             parent_task_id, child_id) = self._parent_goal_projection_fixture(
                tmp, task_id="task-cross-session", busy=True,
                parent_status="running", parent_phase="run",
                parent_next_action="await_model")
            second = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                }]
                first_result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch_id,
                })
                self.assertEqual(
                    first_result["parent_projection_status"], "deferred")
                with session.lock:
                    session.busy = False
                    session.active_run_id = ""
                self._persist_parent_goal_projection(
                    session, _bundle,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_reconcile")
                stale_batch = session.store.get_engineer_batch(batch_id)
                before = session.store.get_goal_snapshot(parent_task_id)
                barrier = threading.Barrier(2)
                results = []

                def project(target: ChatSession) -> None:
                    barrier.wait(timeout=5)
                    results.append(
                        target._project_engineer_batch_failure(stale_batch))

                threads = [
                    threading.Thread(target=project, args=(target,))
                    for target in (session, second)
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)
                self.assertEqual(len(results), 2)
                self.assertEqual(
                    [item["parent_projection_status"] for item in results],
                    ["applied", "applied"],
                )
                after = session.store.get_goal_snapshot(parent_task_id)
                self.assertEqual(
                    after["revision"], before["revision"] + 1)
                self.assertEqual(
                    after["state"]["failure_classification"],
                    "MODEL_REFUSAL",
                )
                goal_events = sum(
                    sum(
                        1 for event in target.hub.snapshot()
                        if event.get("kind") == "goal_state"
                    )
                    for target in (session, second)
                )
                self.assertEqual(goal_events, 1)
            finally:
                second.close()
                session.close()

    def test_reconcile_engineer_batch_keeps_grade_when_one_child_budget_exhausts(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle("batch-mixed-first", profile,
                                 step_id="step-mixed-a", intent_id="intent-mixed-a",
                                 path="workspace/a.txt")
            second = self._bundle("batch-mixed-second", profile,
                                  step_id="step-mixed-b", intent_id="intent-mixed-b",
                                  path="workspace/b.txt")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_ids = [child["child_id"] for child in started["children"]]
                grade = BinaryGrade.from_envelope(
                    first.engineer_envelope,
                    (BinaryScore("exists", 1, ("tool_success",)),),
                    "automated_check",
                ).to_dict()
                bridge.snapshot_records = [
                    {"child_id": child_ids[0], "status": "completed",
                     "grade": grade},
                    {"child_id": child_ids[1], "status": "budget_exceeded"},
                ]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["classification"], "BUDGET_EXCEEDED")
                batch = next(item for item in result["engineer_batches"]
                             if item["batch_id"] == started["batch_id"])
                self.assertEqual(batch["status"], "failed")
                self.assertEqual(batch["children"][0]["status"], "completed")
                self.assertEqual(batch["children"][0]["grade"], grade)
                self.assertEqual(batch["children"][1]["status"], "failed")
                self.assertNotIn("grade", batch["children"][1])
            finally:
                session.close()

    def test_reconcile_engineer_batch_keeps_durable_success_when_event_publish_fails(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-reconcile-event-failure", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "completed",
                }]
                original_publish = session.hub.publish

                def fail_reconciled_event(kind, **payload):
                    if kind == "engineer_batch_reconciled":
                        raise RuntimeError("event ledger unavailable")
                    return original_publish(kind, **payload)

                with patch.object(session.hub, "publish",
                                  side_effect=fail_reconciled_event):
                    result = session.goal_action({
                        "action": "reconcile_engineer_batch",
                        "batch_id": started["batch_id"],
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["event_publish_failed"])
                stored = session.store.get_engineer_batch(started["batch_id"])
                self.assertEqual(stored["status"], "completed")
                self.assertEqual(stored["children"][0]["status"], "completed")
            finally:
                session.close()

    def test_reconcile_failed_snapshot_projects_highest_safe_failure_without_leaks(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle(
                "batch-failed-first", profile, step_id="step-a",
                path="workspace/a.txt", intent_id="intent-a")
            second = self._bundle(
                "batch-failed-second", profile, step_id="step-b",
                path="workspace/b.txt", intent_id="intent-b")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [
                        first.engineer_envelope.task_id,
                        second.engineer_envelope.task_id,
                    ],
                })
                self.assertTrue(started["ok"])
                child_ids = [child["child_id"] for child in started["children"]]
                bridge.snapshot_records = [{
                    "child_id": child_ids[1],
                    "status": "failed",
                    "classification": "MODEL_REFUSAL",
                    "error_code": "unknown",
                    "error": "ERROR_SECRET",
                    "task": "TASK_SECRET",
                    "summary": "SUMMARY_SECRET",
                    "tool_output": "TOOL_OUTPUT_SECRET",
                    "raw_output": "RAW_OUTPUT_SECRET",
                    "credential": "CREDENTIAL_SECRET",
                    "run_id": "RUN_ID_SECRET",
                    "usage": {"tokens": 99},
                    "Prompt": "PROMPT_SECRET",
                    "model_output": "MODEL_OUTPUT_SECRET",
                    "exception": "EXCEPTION_SECRET",
                }, {
                    "child_id": child_ids[0],
                    "status": "failed",
                    "classification": "TRANSPORT_ERROR",
                    "error_code": "connection",
                    "error": "ERROR_SECRET_FIRST",
                    "task": "TASK_SECRET_FIRST",
                    "summary": "SUMMARY_SECRET_FIRST",
                    "tool_output": "TOOL_OUTPUT_SECRET_FIRST",
                    "raw_output": "RAW_OUTPUT_SECRET_FIRST",
                    "credential": "CREDENTIAL_SECRET_FIRST",
                    "run_id": "RUN_ID_SECRET_FIRST",
                    "usage": {"tokens": 100},
                    "Prompt": "PROMPT_SECRET_FIRST",
                    "model_output": "MODEL_OUTPUT_SECRET_FIRST",
                    "exception": "EXCEPTION_SECRET_FIRST",
                }]

                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })

                self.assertTrue(result["ok"])
                self.assertEqual(result["classification"], "MODEL_REFUSAL")
                self.assertEqual(result["error_code"], "unknown")
                event = next(item for item in reversed(session.hub.snapshot())
                             if item["kind"] == "engineer_batch_reconciled")
                self.assertEqual(event["classification"], "MODEL_REFUSAL")
                self.assertEqual(event["error_code"], "unknown")
                stored = session.store.get_engineer_batch(started["batch_id"])
                self.assertEqual(stored["status"], "failed")
                self.assertNotIn("classification", stored["children"][0])
                self.assertNotIn("error_code", stored["children"][0])
                serialized = json.dumps({
                    "result": result, "event": event, "stored": stored,
                }, ensure_ascii=False)
                for secret in (
                        "ERROR_SECRET", "TASK_SECRET", "SUMMARY_SECRET",
                        "TOOL_OUTPUT_SECRET", "RAW_OUTPUT_SECRET",
                        "CREDENTIAL_SECRET", "RUN_ID_SECRET", "PROMPT_SECRET",
                        "MODEL_OUTPUT_SECRET", "EXCEPTION_SECRET",
                ):
                    self.assertNotIn(secret, serialized)
            finally:
                session.close()

    def test_reconcile_single_child_accepted_grade_enters_sqlite_as_safe_projection(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-grade-accepted", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                grade = BinaryGrade.from_envelope(
                    bundle.engineer_envelope,
                    (BinaryScore("exists", 1, ("tool_success",)),),
                    "automated_check",
                ).to_dict()
                bridge.snapshot_records = [{
                    "child_id": child_id,
                    "status": "completed",
                    "grade": grade,
                    "raw_output": "TOOL_RAW_SECRET",
                    "task": "PROMPT_SECRET",
                    "credential": "TOKEN_SECRET",
                }]

                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })

                self.assertTrue(result["ok"])
                batch = next(item for item in result["engineer_batches"]
                             if item["batch_id"] == started["batch_id"])
                self.assertEqual(batch["status"], "completed")
                self.assertEqual(batch["children"][0]["grade"], grade)
                aggregate = batch["aggregate_grade"]
                self.assertEqual(aggregate["status"], "accepted")
                self.assertEqual(aggregate["authority"], "automated_check")
                self.assertEqual(aggregate["batch_id"], started["batch_id"])
                self.assertEqual(aggregate["goal_id"], bundle.engineer_envelope.goal_id)
                self.assertEqual(aggregate["task_ids"], [bundle.engineer_envelope.task_id])
                self.assertEqual(aggregate["child_count"], 1)
                self.assertEqual(aggregate["accepted_count"], 1)
                self.assertEqual(aggregate["rubric_hashes"], [grade["rubric_hash"]])
                self.assertEqual(aggregate["evidence_refs"], ["tool_success"])
                self.assertEqual(aggregate["children"], [{
                    "child_id": child_id,
                    "task_id": bundle.engineer_envelope.task_id,
                    "grade_status": "accepted",
                    "rubric_hash": grade["rubric_hash"],
                    "envelope_hash": grade["envelope_hash"],
                    "evidence_refs": ["tool_success"],
                }])
                event = next(item for item in reversed(session.hub.snapshot())
                             if item["kind"] == "engineer_batch_reconciled")
                self.assertEqual(event["children"][0]["grade"], grade)
                serialized = json.dumps({
                    "result": result, "event": event,
                    "stored": session.store.get_engineer_batch(started["batch_id"]),
                }, ensure_ascii=False)
                for secret in ("TOOL_RAW_SECRET", "PROMPT_SECRET", "TOKEN_SECRET"):
                    self.assertNotIn(secret, serialized)
                self.assertNotIn("ToolResult", serialized)
                self.assertNotIn("raw_output", serialized)
            finally:
                session.close()

    def test_reconcile_rejects_accepted_grade_with_empty_required_evidence(self):
        def remove_required_evidence(grade):
            grade["item_scores"] = [{
                "rubric_id": "exists", "score": 1, "evidence_refs": [],
            }]
            grade["evidence_refs"] = []
            return grade

        result, stored, serialized = self._reconcile_grade_snapshot(
            remove_required_evidence)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "batch_reconcile_failed")
        self.assertEqual(stored["status"], "running")
        self.assertNotIn("grade", stored["children"][0])
        self.assertNotIn('"item_scores"', serialized)

    def test_reconcile_rejects_grade_with_unknown_rubric_id(self):
        def replace_rubric_id(grade):
            grade["item_scores"] = [{
                "rubric_id": "unknown-rubric", "score": 1,
                "evidence_refs": ["tool_success"],
            }]
            return grade

        result, stored, serialized = self._reconcile_grade_snapshot(
            replace_rubric_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "batch_reconcile_failed")
        self.assertEqual(stored["status"], "running")
        self.assertNotIn("grade", stored["children"][0])
        self.assertNotIn("unknown-rubric", serialized)

    def test_reconcile_rejects_grade_with_generation_mismatch(self):
        def replace_generation(grade):
            grade["generation"] = 999
            return grade

        result, stored, serialized = self._reconcile_grade_snapshot(
            replace_generation)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "batch_reconcile_failed")
        self.assertEqual(stored["status"], "running")
        self.assertNotIn("grade", stored["children"][0])
        self.assertNotIn("999", serialized)

    def test_reconcile_accepts_grade_matching_approved_envelope(self):
        result, stored, _serialized = self._reconcile_grade_snapshot(lambda grade: grade)
        self.assertTrue(result["ok"])
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["children"][0]["status"], "completed")
        self.assertEqual(stored["children"][0]["grade"]["status"], "accepted")
        self.assertEqual(stored["children"][0]["receipt_authority"], "oi_supervisor")
        self.assertRegex(stored["children"][0]["receipt_hash"], r"^[0-9a-f]{64}$")

    def test_reconcile_rejects_grade_evidence_outside_approved_allowlist(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-grade-evidence-bound", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                child_id = started["children"][0]["child_id"]
                malicious = BinaryGrade.from_envelope(
                    bundle.engineer_envelope,
                    (BinaryScore("exists", 1, ("TOKEN_SECRET",)),),
                    "automated_check",
                ).to_dict()
                bridge.snapshot_records = [{
                    "child_id": child_id, "status": "completed",
                    "grade": malicious,
                }]

                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })

                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "batch_reconcile_failed")
                stored = session.store.get_engineer_batch(started["batch_id"])
                self.assertEqual(stored["status"], "running")
                self.assertNotIn("grade", stored["children"][0])
                serialized = json.dumps({
                    "result": result, "stored": stored,
                    "events": session.hub.snapshot(),
                }, ensure_ascii=False)
                self.assertNotIn("TOKEN_SECRET", serialized)
            finally:
                session.close()

    def test_engineer_bridge_redacts_receipts_and_disables_child_journal(self):
        class _CaptureWorker:
            def __init__(self, spec, **_kwargs):
                self.spec = spec
                self.journal = None

        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            adapter = OpenAIChatAdapter(
                base_url="http://127.0.0.1:1/v1", model=profile.model_id,
                api_key="", stream=False, max_attempts=1)
            session = ChatSession(Path(tmp), adapter=adapter,
                                  executor=_FakeExecutor())
            try:
                bundle = self._bundle("bridge-redaction", profile)
                session.goal_contract_bundle = bundle
                session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
                session.active_run_id = "parent-run"
                bridge = session.subagent_bridge
                budget = RequestAttemptBudget(2, 64)
                engineer_request = engineer_subagent_request(
                    bundle.engineer_envelope)
                ordinary_request = type(engineer_request)(
                    task="ordinary-task", label="ordinary-child")
                with patch(
                        "harness.tools.web_chat.subagents._trusted_engineer_target_model",
                        return_value=None), patch(
                        "harness.tools.web_chat.subagents.ProcessWorkerRuntime",
                        _CaptureWorker):
                    engineer_child = bridge._build_child(
                        budget, "engineer-child", engineer_request)
                    ordinary_child = bridge._build_child(
                        budget, "ordinary-child", ordinary_request)

                self.assertFalse(
                    engineer_child.runtime.spec.payload["journal_enabled"])
                self.assertIsNone(engineer_child.runtime.journal)
                self.assertIsNone(session.store.get_session(
                    f"{session.session_id}-sub-engineer-child"))
                self.assertTrue(
                    ordinary_child.runtime.spec.payload["journal_enabled"])
                self.assertIs(ordinary_child.runtime.journal, session.store)
                self.assertIsNotNone(session.store.get_session(
                    f"{session.session_id}-sub-ordinary-child"))

                bridge.records["engineer-child"] = {
                    "child_id": "engineer-child", "role": "engineer",
                    "engineer_envelope": True,
                }
                receipt = SimpleNamespace(
                    child_id="engineer-child", status="completed", turns=1,
                    usage={"tokens": 1}, summary="ANSWER_SECRET",
                    run_id="engineer-run",
                )
                bridge._record_receipt(receipt)
                bridge._relay_child_event("engineer-child", RuntimeEvent(
                    event_id="event-1", session_id="child", run_id="engineer-run",
                    turn_id="turn-1", sequence=1, kind="answer",
                    payload={
                        "text": "ANSWER_SECRET", "error": "ERROR_SECRET",
                        "tool_calls": ["TOOL_SECRET"], "turn": 1,
                        "status": "answered", "budget": 3,
                    },
                ))
                self.assertEqual(receipt.summary, "ANSWER_SECRET")
                serialized = json.dumps({
                    "records": bridge.records,
                    "events": session.hub.snapshot(),
                }, ensure_ascii=False)
                for secret in ("ANSWER_SECRET", "ERROR_SECRET", "TOOL_SECRET"):
                    self.assertNotIn(secret, serialized)
                self.assertTrue(bridge.records["engineer-child"]["redacted"])
                self.assertEqual(bridge.records["engineer-child"]["summary"], "")
            finally:
                session.close()

    def test_engineer_tool_events_relay_safe_lifecycle_metadata_only(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                bridge = session.subagent_bridge
                child_id = "engineer-tool-events"
                bridge.records[child_id] = {
                    "child_id": child_id, "role": "engineer",
                    "engineer_envelope": True,
                }
                common = {
                    "call_id": "call-safe",
                    "name": "read_file",
                    "arguments": "ARGUMENT_SECRET",
                    "output_preview": "OUTPUT_SECRET",
                    "error": "ERROR_SECRET",
                    "artifact_uri": "PATH_SECRET",
                    "status": "completed",
                    "duration_seconds": 0.25,
                    "output_chars": 17,
                    "side_effect_unknown": False,
                }
                for sequence, kind in enumerate(
                        ("tool_started", "tool_completed"), start=1):
                    bridge._relay_child_event(child_id, RuntimeEvent(
                        event_id=f"event-{sequence}", session_id="child",
                        run_id="child-run", turn_id="turn-1", sequence=sequence,
                        kind=kind, payload=common,
                    ))

                events = [item for item in session.hub.snapshot()
                          if item["kind"] == "subagent_tool_event"]
                self.assertEqual([item["event_kind"] for item in events],
                                 ["tool_started", "tool_completed"])
                self.assertEqual([item["name"] for item in events],
                                 ["read_file", "read_file"])
                self.assertEqual([item["child_sequence"] for item in events],
                                 [1, 2])
                serialized = json.dumps(events, ensure_ascii=False)
                for secret in (
                        "ARGUMENT_SECRET", "OUTPUT_SECRET", "ERROR_SECRET",
                        "PATH_SECRET"):
                    self.assertNotIn(secret, serialized)
                self.assertTrue(events[1]["has_error"])
            finally:
                session.close()

    def test_engineer_receipt_status_gates_binary_grade(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                bundle = self._bundle("receipt-status-gate")
                bridge = session.subagent_bridge
                child_id = "receipt-status-child"
                with bridge._lock:
                    bridge._engineer_envelopes[child_id] = bundle.engineer_envelope
                    bridge._engineer_tool_evidence_refs[child_id] = {"tool_success"}
                    bridge._engineer_tool_seen.add(child_id)

                for status in ("failed", "cancelled", "needs_reconciliation"):
                    bridge.records[child_id] = {
                        "child_id": child_id, "role": "engineer",
                        "engineer_envelope": True,
                    }
                    bridge._record_receipt(SimpleNamespace(
                        child_id=child_id, status=status, turns=1,
                        usage={"tokens": 1}, summary="private answer",
                        run_id=f"run-{status}",
                    ))
                    self.assertNotIn("grade", bridge.records[child_id])

                bridge.records[child_id] = {
                    "child_id": child_id, "role": "engineer",
                    "engineer_envelope": True,
                }
                bridge._record_receipt(SimpleNamespace(
                    child_id=child_id, status="completed", turns=1,
                    usage={"tokens": 1}, summary="private answer",
                    run_id="run-completed",
                ))
                self.assertEqual(
                    bridge.records[child_id]["grade"]["status"], "accepted")
            finally:
                session.close()

    def test_engineer_bridge_tool_callback_grades_and_reconciles_to_sqlite(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            executor = _FakeExecutor()
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=executor)
            try:
                bundle = self._bundle("bridge-offline-chain", profile)
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = session.subagent_bridge
                bridge._dispatcher = _BatchDispatcher("parent-run")
                session.active_run_id = "parent-run"
                child_id = "offline-engineer-child"
                child_session_id = f"{session.session_id}-sub-{child_id}"
                envelope = bundle.engineer_envelope
                with bridge._lock:
                    bridge._engineer_envelopes[child_id] = envelope
                    bridge._engineer_tool_evidence_refs[child_id] = set()
                    bridge._engineer_tool_seen.discard(child_id)

                broker = ParentSubagentBroker(
                    child_id=child_id, session_id=child_session_id,
                    workspace=str(session.workspace),
                    tool_specs={"read_file": WEB_TOOL_SPECS["read_file"]},
                    executor=executor, policy=session.policy,
                    cancel_event=threading.Event(), journal=lambda: None,
                    path_allowlist=envelope.path_allowlist,
                    on_tool_result=lambda call, result: (
                        bridge._observe_engineer_tool_result(
                            child_id, envelope, call, result)),
                )
                call = ToolCall(
                    "offline-read", "read_file", {"path": "workspace/a.txt"})
                payload = {
                    "call": to_wire(call), "session_id": child_session_id,
                    "run_id": "child-run", "workspace": str(session.workspace),
                }
                preflight = broker("tool_preflight", payload)
                self.assertTrue(preflight["ok"])
                normalized = from_wire(preflight["normalized_call"])
                result = from_wire(broker("tool", {
                    **payload, "call": to_wire(normalized),
                    "preflight": preflight["preflight"],
                }))
                self.assertEqual(result.status, "completed")
                self.assertIn("tool_success", bridge._engineer_tool_evidence_refs[
                    child_id])

                bridge._record_receipt(SimpleNamespace(
                    child_id=child_id, status="completed", turns=1,
                    usage={"tokens": 1}, summary="private answer",
                    run_id="child-run"))
                grade = bridge.records[child_id].get("grade")
                self.assertIsInstance(grade, dict)

                batch_id = "batch-offline-chain"
                session.store.create_engineer_batch(
                    session.session_id, batch_id, proposal["goal_id"],
                    "parent-run", proposal["proposal_id"],
                    proposal["bundle_set_hash"], [envelope.task_id],
                    status="starting")
                session.store.update_engineer_batch(
                    session.session_id, batch_id, "running", children=[{
                        "child_id": child_id, "task_id": envelope.task_id,
                        "envelope_hash": envelope.envelope_hash,
                        "prompt_profile_id": profile.prompt_id,
                        "status": "running",
                    }], expected_status="starting")

                result = session.goal_action({
                    "action": "reconcile_engineer_batch", "batch_id": batch_id,
                })
                self.assertTrue(result["ok"])
                stored = session.store.get_engineer_batch(batch_id)
                self.assertEqual(stored["status"], "completed")
                self.assertEqual(stored["children"][0]["grade"], grade)
                self.assertNotIn("private answer", json.dumps({
                    "result": result, "stored": stored,
                    "events": session.hub.snapshot(),
                }, ensure_ascii=False))
            finally:
                session.close()

    def test_reconcile_completed_child_without_grade_does_not_invent_grade(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-grade-missing", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                child_id = started["children"][0]["child_id"]
                bridge.snapshot_records = [{
                    "child_id": child_id, "status": "completed",
                }]

                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })

                self.assertTrue(result["ok"])
                child = next(item for item in result["engineer_batches"][0]["children"]
                             if item["child_id"] == child_id)
                self.assertEqual(child["status"], "completed")
                self.assertNotIn("grade", child)
                self.assertIsNone(result["engineer_batches"][0]["aggregate_grade"])
                self.assertEqual(
                    session.store.get_engineer_batch(started["batch_id"])["status"],
                    "completed",
                )
            finally:
                session.close()

    def test_reconcile_rejected_grade_keeps_batch_completed_without_aggregate(self):
        def reject_grade(grade):
            grade["item_scores"] = [{
                "rubric_id": "exists", "score": 0, "evidence_refs": [],
            }]
            grade["evidence_refs"] = []
            grade["status"] = "rejected"
            return grade

        result, stored, _serialized = self._reconcile_grade_snapshot(reject_grade)
        self.assertTrue(result["ok"])
        self.assertEqual(stored["status"], "completed")
        self.assertIsNone(stored["aggregate_grade"])

    def test_reconcile_rejects_single_child_grade_with_wrong_binding(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-grade-binding", profile)
            foreign = self._bundle("batch-grade-foreign", profile,
                                  path="workspace/foreign.txt",
                                  intent_id="intent-foreign")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                child_id = started["children"][0]["child_id"]
                foreign_grade = BinaryGrade.from_envelope(
                    foreign.engineer_envelope,
                    (BinaryScore("exists", 1, ("tool_success",)),),
                    "automated_check",
                ).to_dict()
                bridge.snapshot_records = [{
                    "child_id": child_id, "status": "completed",
                    "grade": foreign_grade,
                }]

                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })

                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "batch_reconcile_failed")
                stored = session.store.get_engineer_batch(started["batch_id"])
                self.assertEqual(stored["status"], "running")
                self.assertNotIn("grade", stored["children"][0])
                self.assertNotIn("batch-grade-foreign", json.dumps(result))
            finally:
                session.close()

    def test_reconcile_engineer_batch_missing_child_requires_recovery(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle("batch-reconcile-first", profile,
                                 step_id="step-a", path="workspace/a.txt",
                                 intent_id="intent-a")
            second = self._bundle("batch-reconcile-second", profile,
                                  step_id="step-b", path="workspace/b.txt",
                                  intent_id="intent-b")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [
                        first.engineer_envelope.task_id,
                        second.engineer_envelope.task_id,
                    ],
                })
                self.assertTrue(started["ok"])
                bridge.snapshot_records = [{
                    "child_id": started["children"][0]["child_id"],
                    "status": "completed",
                }]
                result = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                self.assertTrue(result["ok"])
                batch = next(item for item in result["engineer_batches"]
                             if item["batch_id"] == started["batch_id"])
                self.assertEqual(batch["status"], "recovery_required")
                self.assertEqual(
                    [child["status"] for child in batch["children"]],
                    ["completed", "needs_reconciliation"],
                )
            finally:
                session.close()

    def test_reconcile_engineer_batch_rejects_parent_mismatch_and_missing_snapshot(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-reconcile-binding", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                bridge.dispatcher._parent_run_id = "other-run"
                mismatch = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                self.assertFalse(mismatch["ok"])
                self.assertEqual(mismatch["error_code"], "parent_run_mismatch")
                bridge.dispatcher._parent_run_id = "parent-run"

                class _NoSnapshotBridge:
                    dispatcher = _BatchDispatcher("parent-run")

                session.subagent_bridge = _NoSnapshotBridge()
                unavailable = session.goal_action({
                    "action": "reconcile_engineer_batch",
                    "batch_id": started["batch_id"],
                })
                self.assertFalse(unavailable["ok"])
                self.assertEqual(unavailable["error_code"], "snapshot_unavailable")
                self.assertEqual(
                    session.store.get_engineer_batch(started["batch_id"])["status"],
                    "running")
            finally:
                session.close()

    def test_auto_reconcile_engineer_batches_has_safe_boundary_degradation(self):
        """证明无批次、父 run 不匹配和 snapshot 异常不改 Goal 终态。"""
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp) / "empty", adapter=_FakeModel(),
                executor=_FakeExecutor())
            try:
                class _NoSnapshotBridge:
                    dispatcher = _BatchDispatcher("parent-run")

                    def snapshot(self):
                        raise RuntimeError("SNAPSHOT_SECRET")

                session.subagent_bridge = _NoSnapshotBridge()
                session._auto_reconcile_engineer_batches("parent-run")
                self.assertFalse(any(
                    event.get("kind") == "log"
                    and event.get("message") == (
                        "engineer batch auto reconciliation was unavailable")
                    for event in session.hub.snapshot()))
            finally:
                session.close()

            session = ChatSession(
                Path(tmp) / "mismatch", adapter=_FakeModel(),
                executor=_FakeExecutor())
            try:
                profile = self._engineer_profile()
                bundle = self._bundle(
                    "batch-auto-mismatch", profile, intent_id="intent-auto-mismatch")
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge(parent_run_id="parent-run")
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                bridge.dispatcher._parent_run_id = "other-parent"
                session._auto_reconcile_engineer_batches("parent-run")
                self.assertEqual(
                    session.store.get_engineer_batch(started["batch_id"])["status"],
                    "running")
                warning = [event for event in session.hub.snapshot()
                           if event.get("kind") == "log"
                           and event.get("message") == (
                               "engineer batch auto reconciliation was unavailable")]
                self.assertEqual(len(warning), 1)
            finally:
                session.close()

            session = ChatSession(
                Path(tmp) / "snapshot-error", adapter=_FakeModel(),
                executor=_FakeExecutor())
            try:
                profile = self._engineer_profile()
                bundle = self._bundle(
                    "batch-auto-snapshot-error", profile,
                    intent_id="intent-auto-snapshot-error")
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _ReconcileBridge(parent_run_id="parent-run")
                bridge.snapshot = lambda: (_ for _ in ()).throw(
                    RuntimeError("SNAPSHOT_SECRET"))
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                started = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertTrue(started["ok"])
                session._goal["status"] = "running"
                session._auto_reconcile_engineer_batches("parent-run")
                self.assertEqual(
                    session.store.get_engineer_batch(started["batch_id"])["status"],
                    "running")
                self.assertEqual(session._goal["status"], "running")
                warning = [event for event in session.hub.snapshot()
                           if event.get("kind") == "log"
                           and event.get("message") == (
                               "engineer batch auto reconciliation was unavailable")]
                self.assertEqual(len(warning), 1)
                self.assertNotIn("SNAPSHOT_SECRET", json.dumps(warning))
            finally:
                session.close()

    def test_durable_goal_finish_reconciles_engineer_batches_after_parent_close(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-auto-complete", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                with session.lock:
                    session._goal.update(
                        objective=bundle.intent_slice.objective,
                        acceptance=bundle.intent_slice.acceptance,
                        generation=1, intent_hash=bundle.intent_hash,
                        envelope_hash=bundle.envelope_hash,
                        handoff_id=bundle.handoff_id, execution={},
                        status="running")

                request_parent_run_id = "request-run"
                runtime_parent_run_id = "runtime-run"
                bridge = _ReconcileBridge(parent_run_id=runtime_parent_run_id)
                bridge.finished = False
                bridge.finish_run = lambda: setattr(bridge, "finished", True)
                session.subagent_bridge = bridge
                session.active_run_id = request_parent_run_id
                cases = (
                    ("batch-auto-complete", "child-complete",
                     bundle.engineer_envelope.task_id,
                     "completed", "completed"),
                    ("batch-auto-failed", "child-failed",
                     bundle.engineer_envelope.task_id,
                     "failed", "failed"),
                    ("batch-auto-budget", "child-budget",
                     bundle.engineer_envelope.task_id,
                     "budget_exceeded", "failed"),
                    ("batch-auto-reconcile", "child-reconcile",
                     bundle.engineer_envelope.task_id,
                     "unknown-status", "recovery_required"),
                )
                for batch_id, child_id, task_id, snapshot_status, _expected in cases:
                    session.store.create_engineer_batch(
                        session.session_id, batch_id, "goal-web",
                        runtime_parent_run_id,
                        proposal["proposal_id"], proposal["bundle_set_hash"],
                        [task_id], status="starting")
                    session.store.update_engineer_batch(
                        session.session_id, batch_id, "running", children=[{
                            "child_id": child_id, "task_id": task_id,
                            "envelope_hash": bundle.envelope_hash,
                            "prompt_profile_id": profile.prompt_id,
                            "status": "running",
                        }], expected_status="starting")
                session.store.create_engineer_batch(
                    session.session_id, "batch-auto-foreign", "goal-web",
                    "other-parent", proposal["proposal_id"],
                    proposal["bundle_set_hash"], ["task-foreign"], status="starting")
                session.store.update_engineer_batch(
                    session.session_id, "batch-auto-foreign", "running", children=[{
                        "child_id": "child-foreign", "task_id": "task-foreign",
                        "envelope_hash": bundle.envelope_hash,
                        "prompt_profile_id": profile.prompt_id,
                        "status": "running",
                    }], expected_status="starting")
                bridge.snapshot_records = [
                    {
                        "child_id": child_id, "status": snapshot_status,
                        "summary": "SUMMARY_SECRET", "tool_output": "TOOL_OUTPUT_SECRET",
                        "run_id": "CHILD_RUN_SECRET",
                    }
                    for _batch_id, child_id, _task_id, snapshot_status, _expected
                    in cases
                ]

                with patch(
                        "harness.tools.web_chat.server.GoalController.run_durable",
                        return_value={
                            "status": "completed", "run_id": runtime_parent_run_id,
                            "phase": "done", "next_action": "", "reason": "",
                        }):
                    accepted, error = session._start_durable_goal("parent prompt")
                self.assertTrue(accepted, error)
                _wait_idle(session)

                self.assertTrue(bridge.finished)
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "completed")
                expected = {
                    "batch-auto-complete": ("completed", "completed"),
                    "batch-auto-failed": ("failed", "failed"),
                    "batch-auto-budget": ("failed", "failed"),
                    "batch-auto-reconcile": ("recovery_required",
                                              "needs_reconciliation"),
                    "batch-auto-foreign": ("running", "running"),
                }
                batches = session.store.list_engineer_batches(session.session_id)
                self.assertEqual(len(batches), len(expected))
                for batch in batches:
                    batch_status, child_status = expected[batch["batch_id"]]
                    self.assertEqual(batch["status"], batch_status)
                    self.assertEqual(batch["children"][0]["status"], child_status)
                    if batch["batch_id"] == "batch-auto-budget":
                        self.assertIn("receipt_hash", batch["children"][0])
                        self.assertNotIn("grade", batch["children"][0])
                serialized = json.dumps(batches, ensure_ascii=False)
                for forbidden in (
                        "SUMMARY_SECRET", "TOOL_OUTPUT_SECRET", "CHILD_RUN_SECRET"):
                    self.assertNotIn(forbidden, serialized)
            finally:
                session.close()

    def test_start_engineer_batch_refuses_dispatch_when_ledger_write_fails(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-ledger-failure", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                with patch.object(session.store, "create_engineer_batch",
                                  side_effect=RuntimeError("disk full")):
                    rejected = session.goal_action({
                        "action": "start_engineer_batch",
                        "proposal_id": proposal["proposal_id"],
                        "bundle_set_hash": proposal["bundle_set_hash"],
                        "task_ids": [bundle.engineer_envelope.task_id],
                    })
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"], "batch_start_failed")
                self.assertEqual(bridge.calls, [])
                self.assertEqual(session.store.list_engineer_batches(session.session_id), [])
            finally:
                session.close()

    def test_start_engineer_batch_rolls_back_children_when_running_ledger_update_fails(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-running-ledger-retry", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))

                class _RollbackBridge(_BatchBridge):
                    def __init__(self):
                        super().__init__()
                        self.cancelled = []

                    def cancel(self, child_id):
                        self.cancelled.append(child_id)
                        return False

                    def result(self, child_id):
                        return "cancelled", None, ""

                bridge = _RollbackBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                original_update = session.store.update_engineer_batch
                calls = 0

                def fail_once(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise RuntimeError("database locked")
                    return original_update(*args, **kwargs)

                with patch.object(session.store, "update_engineer_batch",
                                  side_effect=fail_once):
                    rejected = session.goal_action({
                        "action": "start_engineer_batch",
                        "proposal_id": proposal["proposal_id"],
                        "bundle_set_hash": proposal["bundle_set_hash"],
                        "task_ids": [bundle.engineer_envelope.task_id],
                    })
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"], "batch_start_failed")
                self.assertEqual(bridge.cancelled, ["child-1"])
                stored = session.store.get_engineer_batch(rejected.get("batch_id"))
                self.assertEqual(stored["status"], "failed")
                self.assertEqual(stored["children"][0]["status"], "cancelled")
                self.assertFalse(session.cancel_event.is_set())
            finally:
                session.close()

    def test_start_engineer_batch_rolls_back_when_started_event_publish_fails(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-event-publish-failure", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))

                class _RollbackBridge(_BatchBridge):
                    def __init__(self):
                        super().__init__()
                        self.cancelled = []

                    def cancel(self, child_id):
                        self.cancelled.append(child_id)
                        return False

                    def result(self, child_id):
                        return "cancelled", None, ""

                bridge = _RollbackBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                original_publish = session.hub.publish

                def fail_started_event(kind, **payload):
                    if kind == "engineer_batch_started":
                        raise RuntimeError("event ledger unavailable")
                    return original_publish(kind, **payload)

                with patch.object(session.hub, "publish",
                                  side_effect=fail_started_event):
                    rejected = session.goal_action({
                        "action": "start_engineer_batch",
                        "proposal_id": proposal["proposal_id"],
                        "bundle_set_hash": proposal["bundle_set_hash"],
                        "task_ids": [bundle.engineer_envelope.task_id],
                    })
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"], "batch_start_failed")
                self.assertEqual(bridge.cancelled, ["child-1"])
                stored = session.store.get_engineer_batch(rejected["batch_id"])
                self.assertEqual(stored["status"], "failed")
                self.assertEqual(stored["children"][0]["status"], "cancelled")
                self.assertFalse(session.cancel_event.is_set())
            finally:
                session.close()

    def test_start_engineer_batch_enters_reconciliation_when_rollback_cannot_be_recorded(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-running-ledger-unknown", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(session, (bundle,))

                class _UnsettledBridge(_BatchBridge):
                    def cancel(self, child_id):
                        return True

                    def result(self, child_id):
                        return "running", None, ""

                bridge = _UnsettledBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                with patch.object(
                        session.store, "update_engineer_batch",
                        side_effect=RuntimeError("database locked")):
                    rejected = session.goal_action({
                        "action": "start_engineer_batch",
                        "proposal_id": proposal["proposal_id"],
                        "bundle_set_hash": proposal["bundle_set_hash"],
                        "task_ids": [bundle.engineer_envelope.task_id],
                    })
                self.assertFalse(rejected["ok"])
                self.assertEqual(
                    rejected["error_code"], "batch_reconciliation_required")
                self.assertEqual(
                    rejected["goal"]["status"], "needs_reconciliation")
                self.assertEqual(
                    rejected["goal"]["next_action"],
                    "reconcile_engineer_batch")
                self.assertTrue(session.cancel_event.is_set())
                event = next(
                    item for item in reversed(session.hub.snapshot())
                    if item["kind"] == "needs_reconciliation")
                self.assertEqual(
                    event["recovery_blocked"], "batch_start_ledger_failure")
                self.assertEqual(
                    session.store.get_engineer_batch(rejected["batch_id"])["status"],
                    "starting")
            finally:
                session.close()

    def test_start_engineer_batch_rejects_goal_and_parent_binding_errors_before_start(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-only", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (bundle,))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                valid = {
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                }

                def matching_goal() -> dict:
                    return {
                        "goal_id": proposal["goal_id"],
                        "generation": proposal["generation"],
                        "contract_bound": True,
                        "status": "running",
                    }

                cases = (
                    ("no_goal", None, True, "parent-run", "no_goal"),
                    ("goal_id", dict(matching_goal(), goal_id="wrong"),
                     True, "parent-run", "goal_binding_mismatch"),
                    ("generation", dict(matching_goal(), generation=2),
                     True, "parent-run", "goal_generation_mismatch"),
                    ("contract_bound", dict(matching_goal(), contract_bound=False),
                     True, "parent-run", "goal_contract_required"),
                    ("inactive", dict(matching_goal(), status="completed"),
                     True, "parent-run", "goal_not_active"),
                    ("paused_safety", dict(
                        matching_goal(), status="paused", phase="safety"),
                     True, "parent-run", "goal_not_active"),
                    ("waiting_approval", dict(
                        matching_goal(), status="waiting_approval"),
                     True, "parent-run", "goal_not_active"),
                    ("recovery_required", dict(
                        matching_goal(), status="recovery_required"),
                     True, "parent-run", "goal_not_active"),
                    ("recovering", dict(matching_goal(), status="recovering"),
                     True, "parent-run", "goal_not_active"),
                    ("cancelling", dict(matching_goal(), status="cancelling"),
                     True, "parent-run", "goal_not_active"),
                    ("not_busy", matching_goal(), False, "parent-run",
                     "parent_run_required"),
                )
                for name, goal, busy, run_id, code in cases:
                    with self.subTest(name=name):
                        session._goal = goal
                        session.busy = busy
                        session.active_run_id = run_id
                        bridge.dispatcher = object()
                        rejected = session.goal_action(valid)
                        self.assertFalse(rejected["ok"])
                        self.assertEqual(rejected["error_code"], code)
                        self.assertEqual(bridge.calls, [])

                session._goal = matching_goal()
                session.busy = True
                session.active_run_id = "parent-run"

                class _MismatchedDispatcher:
                    _parent_run_id = "other-run"

                bridge.dispatcher = _MismatchedDispatcher()
                rejected = session.goal_action(valid)
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"], "parent_run_mismatch")
                self.assertEqual(bridge.calls, [])
            finally:
                session.close()

    def test_start_engineer_batch_queues_only_during_parent_startup_window(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-startup-queue", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (bundle,))
                bridge = _BatchBridge()
                bridge.dispatcher = None
                session.subagent_bridge = bridge
                session._goal = {
                    "goal_id": proposal["goal_id"],
                    "generation": proposal["generation"],
                    "contract_bound": True,
                    "status": "starting",
                }
                session.busy = True
                session.active_run_id = "parent-starting"
                request = {
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                }
                queued = session.goal_action(request)
                self.assertTrue(queued["ok"])
                self.assertTrue(queued["queued"])
                self.assertEqual(bridge.calls, [])
                self.assertIsNotNone(session._pending_engineer_batch)
                duplicate = session.goal_action(request)
                self.assertTrue(duplicate["ok"])
                self.assertTrue(duplicate["queued"])
                self.assertEqual(bridge.calls, [])

                bridge.dispatcher = _BatchDispatcher("parent-starting")
                dispatched = session.goal_action(session._pending_engineer_batch)
                self.assertTrue(dispatched["ok"])
                self.assertIn("batch_id", dispatched)
                self.assertEqual(len(bridge.calls), 1)
                session._pending_engineer_batch = None
            finally:
                session.close()

    def test_start_engineer_batch_does_not_queue_running_goal_without_dispatcher(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-running-no-queue", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (bundle,))
                bridge = _BatchBridge()
                bridge.dispatcher = None
                session.subagent_bridge = bridge
                session._goal = {
                    "goal_id": proposal["goal_id"],
                    "generation": proposal["generation"],
                    "contract_bound": True,
                    "status": "running",
                }
                session.busy = True
                session.active_run_id = "parent-running"
                rejected = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error_code"], "parent_run_required")
                self.assertIsNone(session._pending_engineer_batch)
            finally:
                session.close()

    def test_failed_parent_clears_queued_engineer_batch(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                session._goal = {"status": "starting", "execution": {}}
                session._pending_engineer_batch = {"action": "start_engineer_batch"}
                session._goal_runner_finished({
                    "status": "failed", "reason": "parent failed"
                })
                self.assertIsNone(session._pending_engineer_batch)
                event = next(
                    item for item in reversed(session.hub.snapshot())
                    if item["kind"] == "engineer_batch_queue_result"
                )
                self.assertEqual(event["error_code"], "parent_run_finished")
            finally:
                session.close()

    def test_start_engineer_batch_rechecks_goal_status_inside_final_dispatch_lock(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-paused-race", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (bundle,))

                def pause_goal() -> None:
                    with session.lock:
                        session._goal = dict(session._goal or {}, status="paused")

                bridge = _BatchBridge(before_dispatch=pause_goal)
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "goal_not_active")
                self.assertEqual(bridge.calls, [])
                self.assertEqual(session._goal["status"], "paused")
            finally:
                session.close()

    def test_start_engineer_batch_rejects_binding_task_and_parent_errors_before_start(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            first = self._bundle(
                "batch-first", profile, step_id="step-a",
                path="workspace/a.txt", intent_id="intent-a")
            second = self._bundle(
                "batch-second", profile, step_id="step-b",
                path="workspace/b.txt", intent_id="intent-b")
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (first, second))
                bridge = _BatchBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                valid = {
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [first.engineer_envelope.task_id,
                                 second.engineer_envelope.task_id],
                }
                cases = (
                    (dict(valid, proposal_id="wrong"),
                     "proposal_binding_mismatch"),
                    (dict(valid, bundle_set_hash="0" * 64),
                     "proposal_binding_mismatch"),
                    (dict(valid, task_ids=[first.engineer_envelope.task_id,
                                           first.engineer_envelope.task_id]),
                     "invalid_task_ids"),
                    (dict(valid, task_ids=[first.engineer_envelope.task_id,
                                           "unknown-task"]),
                     "invalid_task_ids"),
                    (dict(valid, task_ids=[]), "invalid_task_ids"),
                    (dict(valid, engineer_envelopes=[]),
                     "invalid_batch_request"),
                )
                for request, code in cases:
                    with self.subTest(code=code, request=request):
                        rejected = session.goal_action(request)
                        self.assertFalse(rejected["ok"])
                        self.assertEqual(rejected["error_code"], code)
                        self.assertEqual(bridge.calls, [])
                bridge.dispatcher = None
                no_parent = session.goal_action(valid)
                self.assertFalse(no_parent["ok"])
                self.assertEqual(no_parent["error_code"], "parent_run_required")
                self.assertEqual(bridge.calls, [])
            finally:
                session.close()

    def test_start_engineer_batch_start_failure_is_generic(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            bundle = self._bundle("batch-only", profile)
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, (bundle,))

                class _FailingBridge(_BatchBridge):
                    def start_engineers(self, envelopes, **kwargs):
                        raise RuntimeError("prompt secret and raw tool output")

                bridge = _FailingBridge()
                session.subagent_bridge = bridge
                session.busy = True
                session.active_run_id = "parent-run"
                result = session.goal_action({
                    "action": "start_engineer_batch",
                    "proposal_id": proposal["proposal_id"],
                    "bundle_set_hash": proposal["bundle_set_hash"],
                    "task_ids": [bundle.engineer_envelope.task_id],
                })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "batch_start_failed")
                self.assertEqual(result["error"], "engineer batch could not start")
                self.assertEqual(result["classification"], "UNKNOWN_ERROR")
                self.assertEqual(result["failure_error_code"], "unknown")
                self.assertNotIn("prompt secret", json.dumps(result))
                self.assertNotIn(
                    "prompt secret", json.dumps(session.hub.snapshot()))
                self.assertFalse(any(
                    item["kind"] == "engineer_batch_started"
                    for item in session.hub.snapshot()))
                batches = session.store.list_engineer_batches(session.session_id)
                self.assertEqual(len(batches), 1)
                self.assertEqual(batches[0]["status"], "failed")
                self.assertNotIn("prompt secret", json.dumps(batches))
            finally:
                session.close()

    def test_start_engineer_batch_start_transport_failure_projects_safe_fields(self):
        cases = (
            (ModelRequestError(
                "model transport secret", kind="connection"),
             "TRANSPORT_ERROR", "connection"),
            (TimeoutError("timeout secret"), "TRANSPORT_ERROR", "timeout"),
            (ConnectionError("connection secret"),
             "TRANSPORT_ERROR", "connection"),
            (ModelRequestError(
                "model capacity secret", kind="rate_limit"),
             "PROVIDER_CAPACITY", "rate_limit"),
            (ModelRequestError(
                "model quota secret", kind="quota_exhausted"),
             "PROVIDER_CAPACITY", "quota_exhausted"),
        )
        for failure, classification, failure_error_code in cases:
            with self.subTest(type=type(failure).__name__):
                with TemporaryDirectory() as tmp:
                    profile = self._engineer_profile()
                    bundle = self._bundle(
                        f"batch-transport-{type(failure).__name__}", profile)
                    session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                          executor=_FakeExecutor())
                    try:
                        proposal = self._persist_approved_batch_proposal(
                            session, (bundle,))

                        class _FailingBridge(_BatchBridge):
                            def start_engineers(self, envelopes, **kwargs):
                                raise failure

                        session.subagent_bridge = _FailingBridge()
                        session.busy = True
                        session.active_run_id = "parent-run"
                        result = session.goal_action({
                            "action": "start_engineer_batch",
                            "proposal_id": proposal["proposal_id"],
                            "bundle_set_hash": proposal["bundle_set_hash"],
                            "task_ids": [bundle.engineer_envelope.task_id],
                        })
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["error_code"],
                                         "batch_start_failed")
                        self.assertEqual(result["classification"],
                                         classification)
                        self.assertEqual(result["failure_error_code"],
                                         failure_error_code)
                        serialized = json.dumps({
                            "result": result,
                            "events": session.hub.snapshot(),
                            "batches": session.store.list_engineer_batches(
                                session.session_id),
                        })
                        for secret in (
                                "model transport secret", "timeout secret",
                                "connection secret"):
                            self.assertNotIn(secret, serialized)
                    finally:
                        session.close()

    def test_start_engineer_batch_rejects_whitespace_in_profile_fingerprints(self):
        base = self._engineer_profile()
        cases = (
            ("prompt_id", f"{base.prompt_id} PROMPT_SECRET"),
            ("prompt_version", f"\tRAW_OUTPUT_SECRET{base.prompt_version}"),
            ("model_id", f"{base.model_id}\nCREDENTIAL_SECRET"),
            ("template_sha256",
             f"{base.template_sha256[:32]} PROMPT_SECRET "
             f"{base.template_sha256[32:]}"),
        )
        for field, value in cases:
            with self.subTest(field=field):
                profile = copy(base)
                object.__setattr__(profile, field, value)
                self.assertEqual(self._engineer_profile(), base)
                with TemporaryDirectory() as tmp:
                    task_id = f"batch-whitespace-{field}"
                    session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                          executor=_FakeExecutor())
                    try:
                        persisted_bundle = self._bundle(task_id, base)
                        proposal = self._persist_approved_batch_proposal(
                            session, (persisted_bundle,))
                        bundle = self._bundle(task_id, profile)
                        bundle_set = GoalContractBundleSet((bundle,))
                        stored = dict(
                            proposal, bundle_set_hash=bundle_set.bundle_set_hash)
                        session._goal_proposal = stored
                        session.goal_contract_bundle = bundle
                        session.goal_contract_bundle_set = bundle_set
                        bridge = _BatchBridge()
                        session.subagent_bridge = bridge
                        session.busy = True
                        session.active_run_id = "parent-run"
                        request = {
                            "action": "start_engineer_batch",
                            "proposal_id": stored["proposal_id"],
                            "bundle_set_hash": bundle_set.bundle_set_hash,
                            "task_ids": [bundle.engineer_envelope.task_id],
                        }
                        with patch.object(session, "_load_goal_proposal",
                                          return_value=stored), \
                                patch.object(session, "_proposal_bundle_set",
                                             return_value=bundle_set):
                            result = session.goal_action(request)
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["error_code"], "batch_start_failed")
                        self.assertEqual(bridge.calls, [])
                        self.assertFalse(any(
                            item["kind"] == "engineer_batch_started"
                            for item in session.hub.snapshot()))
                        self.assertEqual(
                            session.store.list_engineer_batches(session.session_id), [])
                        for forbidden in (
                                "PROMPT_SECRET", "RAW_OUTPUT_SECRET",
                                "CREDENTIAL_SECRET"):
                            self.assertNotIn(forbidden, json.dumps(result))
                            self.assertNotIn(
                                forbidden, json.dumps(session.hub.snapshot()))
                            self.assertNotIn(
                                forbidden,
                                json.dumps(session.store.list_engineer_batches(
                                    session.session_id)))
                    finally:
                        session.close()

    def test_goal_terminal_budget_and_reconciliation_statuses_are_preserved(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                self.assertTrue(session.goal_action({
                    "action": "start", "objective": "objective",
                    "acceptance": "acceptance",
                })["ok"])
                session._goal_run_finished(
                    "budget_exceeded", "run-budget", 1, "max_tokens")
                budget = session.goal_snapshot()["goal"]
                self.assertEqual(budget["status"], "budget_exceeded")
                self.assertEqual(budget["phase"], "budget")
                self.assertEqual(budget["reason"], "max_tokens")

                session._goal_run_finished(
                    "needs_reconciliation", "run-reconcile", 1, "tool_uncertain")
                reconciliation = session.goal_snapshot()["goal"]
                self.assertEqual(reconciliation["status"], "needs_reconciliation")
                self.assertEqual(reconciliation["phase"], "reconciliation")
                self.assertEqual(reconciliation["reason"], "tool_uncertain")
                events = session.hub.snapshot()
                self.assertTrue(any(event["kind"] == "budget_exceeded"
                                    and event["goal"]["status"] == "budget_exceeded"
                                    for event in events))
                self.assertTrue(any(event["kind"] == "needs_reconciliation"
                                    and event["goal"]["status"] == "needs_reconciliation"
                                    for event in events))
            finally:
                session.close()

    def test_goal_run_finished_state_survives_status_event_failure(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=_FakeModel(),
                                  executor=_FakeExecutor())
            try:
                self.assertTrue(session.goal_action({
                    "action": "start", "objective": "objective",
                    "acceptance": "acceptance",
                })["ok"])
                original_publish = session.hub.publish

                def fail_budget_event(kind, **payload):
                    if kind == "budget_exceeded":
                        raise RuntimeError("event ledger unavailable")
                    return original_publish(kind, **payload)

                with patch.object(session.hub, "publish",
                                  side_effect=fail_budget_event):
                    session._goal_run_finished(
                        "budget_exceeded", "run-budget-failed-event", 1,
                        "max_tokens")
                goal = session.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "budget_exceeded")
                self.assertTrue(goal["execution"]["event_publish_failed"])
                self.assertTrue(any(
                    event["kind"] == "goal_state"
                    and event["goal"]["status"] == "budget_exceeded"
                    for event in session.hub.snapshot()))
            finally:
                session.close()

    def test_close_waits_for_goal_worker_before_closing_journal(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), use_journal=True,
                                  defer_catalog=True)
            entered = threading.Event()
            release = threading.Event()

            def worker() -> None:
                entered.set()
                release.wait(timeout=5)

            thread = threading.Thread(target=worker, name="goal-close-test")
            session.thread = thread
            thread.start()
            closer = threading.Thread(target=session.close,
                                      name="goal-close-caller")
            closer.start()
            self.assertTrue(entered.wait(timeout=2))
            time.sleep(0.05)
            self.assertTrue(closer.is_alive())
            release.set()
            closer.join(timeout=2)
            self.assertFalse(closer.is_alive())
            self.assertIsNone(session.store)

    def test_closing_session_does_not_start_context_handoff(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), use_journal=True,
                                  defer_catalog=True)
            try:
                session._goal = {"goal_id": "goal-close", "status": "paused"}
                session._closing = True
                with patch.object(session, "_start_durable_goal",
                                  return_value=(True, "")) as start:
                    session._resume_context_handoff("continue handoff")
                start.assert_not_called()
            finally:
                session.close()

    def test_close_timeout_keeps_journal_open_until_worker_finishes(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), use_journal=True,
                                  defer_catalog=True)
            release = threading.Event()

            def worker() -> None:
                release.wait(timeout=5)

            thread = threading.Thread(target=worker, name="goal-close-timeout")
            session.thread = thread
            thread.start()
            try:
                self.assertFalse(session.close(timeout=0.01))
                self.assertIsNotNone(session.store)
                self.assertTrue(any(
                    event["kind"] == "close_deferred"
                    for event in session.hub.snapshot()))
                release.set()
                self.assertTrue(session.close(timeout=2.0))
                self.assertIsNone(session.store)
            finally:
                release.set()
                if session.store is not None:
                    session.close(timeout=2.0)

    def test_multi_bundle_parent_waits_for_siblings_before_verified_completion(self):
        with TemporaryDirectory() as tmp:
            (_session, bundles, _bundle_set, adapter,
             result, batches, accepted_batch) = (
                self._multi_bundle_adapter_fixture(tmp))
            batches.clear()

            decision = adapter.handle_result(result)

            self.assertEqual(decision.status, "paused")
            self.assertEqual(decision.phase, "verification")
            self.assertEqual(decision.next_action, "verify")
            self.assertEqual(decision.reason, "awaiting_engineer_batch")
            self.assertFalse(decision.verified)
            self.assertIsNotNone(decision.binary_grade)
            self.assertEqual(decision.binary_grade.status, "accepted")
            self.assertEqual(
                decision.binary_grade.task_id,
                bundles[0].engineer_envelope.task_id,
            )
            self.assertEqual(
                decision.binary_grade.evidence_refs, ("tool_success",))

            defect_reproduced = (
                decision.status == "completed" and decision.verified)
            self.assertFalse(defect_reproduced)

            batches.append(accepted_batch)
            completed = adapter.handle_result(result)

            self.assertEqual(completed.status, "completed")
            self.assertEqual(completed.phase, "done")
            self.assertEqual(completed.reason, "verified")
            self.assertTrue(completed.verified)
            self.assertEqual(
                set(completed.evidence_refs),
                {"tool_success", "bundle-evidence-1", "bundle-evidence-2"},
            )
            self.assertEqual(completed.binary_grade.task_id,
                             bundles[0].engineer_envelope.task_id)
            self.assertEqual(
                tuple(score.rubric_id
                      for score in completed.binary_grade.item_scores),
                ("exists",),
            )
            self.assertEqual(
                completed.binary_grade.evidence_refs, ("tool_success",))
            self.assertNotIn(
                "bundle-evidence-1",
                completed.binary_grade.to_dict()["evidence_refs"],
            )

    def test_batch_verifier_evidence_without_accepted_grade_cannot_complete_goal(self):
        with TemporaryDirectory() as tmp:
            bundle = self._bundle(
                "batch-verifier-grade-gate",
                required_evidence=("required-evidence",),
            )
            session = _GoalRoutingSession()
            session.goal_verifier = None
            adapter = WebGoalTaskAdapter(
                session, goal_id=bundle.engineer_envelope.goal_id,
                prompt="batch verifier grade gate", contract_bundle=bundle,
            )
            adapter._engineer_batch_verifier_verdict = lambda: (
                True, ("unbound-evidence",))
            result = RunResult(
                status=RunStatus.COMPLETED,
                messages=[{"role": "assistant", "content": "done"}],
                turns=1, tool_calls=(), tool_results=(), run_id="run-grade-gate",
            )

            decision = adapter.handle_result(result)

            self.assertEqual(decision.status, "paused")
            self.assertFalse(decision.verified)
            self.assertEqual(decision.reason, "awaiting_verification")

    def test_multi_bundle_historical_foreign_proposal_does_not_block_current_batch(self):
        for case in (
                "old_proposal", "old_session", "old_proposal_and_session",
                "corrupt_current_with_same_proposal_completed"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                (_routing_session, _bundles, _bundle_set, adapter,
                 result, batches, accepted_batch) = (
                    self._multi_bundle_adapter_fixture(tmp))
                historical = deepcopy(accepted_batch)
                historical["batch_id"] = "multi-bundle-historical-siblings"
                if case in {"old_proposal", "old_proposal_and_session"}:
                    historical["proposal_id"] = "historical-proposal"
                if case in {"old_session", "old_proposal_and_session"}:
                    historical["session_id"] = "historical-session"
                historical["status"] = (
                    "completed"
                    if case == "corrupt_current_with_same_proposal_completed"
                    else "failed")
                batches.append(historical)
                if case == "corrupt_current_with_same_proposal_completed":
                    accepted_batch["children"] = []

                decision = adapter.handle_result(result)

                if case == "corrupt_current_with_same_proposal_completed":
                    self.assertEqual(decision.status, "paused")
                    self.assertEqual(
                        decision.reason, "awaiting_engineer_batch")
                    self.assertFalse(decision.verified)
                else:
                    self.assertEqual(decision.status, "completed")
                    self.assertEqual(decision.reason, "verified")
                    self.assertTrue(decision.verified)
                    self.assertIsNotNone(decision.binary_grade)
                    self.assertEqual(decision.binary_grade.status, "accepted")

    def test_multi_bundle_completion_rejects_uncovered_or_incomplete_batches(self):
        with TemporaryDirectory() as tmp:
            (_session, bundles, bundle_set, adapter,
             result, batches, accepted_batch) = (
                self._multi_bundle_adapter_fixture(tmp))

            def assert_uncovered():
                decision = adapter.handle_result(result)
                self.assertEqual(decision.status, "paused")
                self.assertEqual(decision.phase, "verification")
                self.assertEqual(decision.reason, "awaiting_engineer_batch")
                self.assertFalse(decision.verified)
                self.assertIsNotNone(decision.binary_grade)
                self.assertEqual(decision.binary_grade.status, "accepted")
                self.assertEqual(
                    decision.binary_grade.task_id,
                    bundles[0].engineer_envelope.task_id,
                )

            missing = json.loads(json.dumps(accepted_batch))
            missing["children"] = missing["children"][:1]
            missing["task_ids"] = missing["task_ids"][:1]
            with self.subTest(case="missing_sibling"):
                batches[:] = [missing]
                assert_uncovered()

            for status in (
                "starting", "running", "recovery_required",
                "needs_reconciliation", "failed",
            ):
                batch = json.loads(json.dumps(accepted_batch))
                batch["status"] = status
                with self.subTest(batch_status=status):
                    batches[:] = [batch]
                    assert_uncovered()

            for status in ("failed", "running", "needs_reconciliation"):
                batch = json.loads(json.dumps(accepted_batch))
                batch["children"][0]["status"] = status
                with self.subTest(child_status=status):
                    batches[:] = [batch]
                    assert_uncovered()

            wrong_hash = json.loads(json.dumps(accepted_batch))
            wrong_hash["bundle_set_hash"] = "f" * 64
            with self.subTest(case="wrong_bundle_set_hash"):
                batches[:] = [wrong_hash]
                assert_uncovered()

            strict_batches = {
                "missing_session_id": lambda batch: batch.pop("session_id"),
                "foreign_session_id": lambda batch: batch.update(
                    session_id="foreign-session"),
                "missing_task_ids": lambda batch: batch.pop("task_ids"),
                "mismatched_task_ids": lambda batch: batch.update(
                    task_ids=[batch["task_ids"][0]]),
                "duplicate_task_ids": lambda batch: batch.update(
                    task_ids=[batch["task_ids"][0], batch["task_ids"][0]]),
                "foreign_receipt_authority": lambda batch: batch["children"][0].update(
                    receipt_authority="foreign-authority"),
                "forged_receipt_hash": lambda batch: batch["children"][0].update(
                    receipt_hash="f" * 64),
            }
            for label, mutate in strict_batches.items():
                batch = json.loads(json.dumps(accepted_batch))
                mutate(batch)
                with self.subTest(case=label):
                    batches[:] = [batch]
                    assert_uncovered()

            wrong_generation = json.loads(json.dumps(accepted_batch))
            wrong_generation["children"][0]["generation"] = 2
            with self.subTest(case="child_generation"):
                batches[:] = [wrong_generation]
                assert_uncovered()

            wrong_envelope = json.loads(json.dumps(accepted_batch))
            wrong_envelope["children"][0]["envelope_hash"] = "f" * 64
            with self.subTest(case="child_envelope_hash"):
                batches[:] = [wrong_envelope]
                assert_uncovered()

            failed_batch = json.loads(json.dumps(accepted_batch))
            failed_batch["batch_id"] = "multi-bundle-failed"
            failed_batch["status"] = "failed"
            with self.subTest(case="failed_sibling_batch"):
                batches[:] = [accepted_batch, failed_batch]
                assert_uncovered()

            self.assertEqual(
                accepted_batch["bundle_set_hash"],
                bundle_set.bundle_set_hash,
            )

    def test_multi_bundle_completion_rejects_unverifiable_child_grades(self):
        with TemporaryDirectory() as tmp:
            (_session, bundles, _bundle_set, adapter,
             result, batches, accepted_batch) = (
                self._multi_bundle_adapter_fixture(tmp))
            first_bundle = bundles[1]

            def assert_uncovered(batch, label):
                with self.subTest(case=label):
                    batches[:] = [batch]
                    decision = adapter.handle_result(result)
                    self.assertEqual(decision.status, "paused")
                    self.assertEqual(decision.reason,
                                     "awaiting_engineer_batch")
                    self.assertFalse(decision.verified)
                    self.assertEqual(
                        decision.binary_grade.task_id,
                        bundles[0].engineer_envelope.task_id,
                    )

            rejected = self._multi_bundle_grade(
                first_bundle, "bundle-evidence-1").to_dict()
            rejected["item_scores"] = [{
                "rubric_id": "exists", "score": 0, "evidence_refs": [],
            }]
            rejected["status"] = "rejected"
            rejected["evidence_refs"] = []
            batch = json.loads(json.dumps(accepted_batch))
            batch["children"][0]["grade"] = rejected
            assert_uncovered(batch, "grade_rejected")

            needs_reconciliation = self._multi_bundle_grade(
                first_bundle, "bundle-evidence-1").to_dict()
            needs_reconciliation["item_scores"][0]["evidence_refs"] = []
            needs_reconciliation["status"] = "needs_reconciliation"
            needs_reconciliation["evidence_refs"] = []
            batch = json.loads(json.dumps(accepted_batch))
            batch["children"][0]["grade"] = needs_reconciliation
            assert_uncovered(batch, "grade_needs_reconciliation")

            for field, value in (
                ("goal_id", "foreign-goal"),
                ("task_id", first_bundle.engineer_envelope.task_id + "-other"),
                ("envelope_hash", "f" * 64),
                ("generation", 2),
                ("rubric_hash", "f" * 64),
            ):
                batch = json.loads(json.dumps(accepted_batch))
                batch["children"][0]["grade"][field] = value
                assert_uncovered(batch, f"grade_{field}")

            batch = json.loads(json.dumps(accepted_batch))
            batch["children"][0]["grade"]["evidence_refs"] = []
            assert_uncovered(batch, "grade_not_recomputable")

            batch = json.loads(json.dumps(accepted_batch))
            batch["children"][0]["receipt_hash"] = ""
            assert_uncovered(batch, "empty_receipt_hash")

    def test_multi_bundle_completion_applies_explicit_batch_verifier_gate(self):
        with TemporaryDirectory() as tmp:
            (session, bundles, _bundle_set, adapter,
             result, batches, _accepted_batch) = (
                self._multi_bundle_adapter_fixture(
                    tmp,
                    sibling_required=(
                        "verifier:sibling-check", "bundle-evidence-2",
                    ),
                ))

            waiting = adapter.handle_result(result)
            self.assertEqual(waiting.status, "paused")
            self.assertEqual(waiting.reason, "awaiting_verification")
            self.assertFalse(waiting.verified)
            self.assertEqual(waiting.binary_grade.status, "accepted")

            session.engineer_batch_verifier = lambda _projection: {
                "verified": False, "evidence_refs": [],
            }
            refused = adapter.handle_result(result)
            self.assertEqual(refused.status, "paused")
            self.assertEqual(refused.reason, "awaiting_verification")
            self.assertFalse(refused.verified)
            self.assertEqual(refused.binary_grade.status, "accepted")

            session.engineer_batch_verifier = lambda _projection: {
                "verified": True, "evidence_refs": ["unbound:claim"],
            }
            unbound = adapter.handle_result(result)
            self.assertEqual(unbound.status, "paused")
            self.assertEqual(unbound.reason, "awaiting_verification")
            self.assertFalse(unbound.verified)

            calls = []

            def verifier(projection):
                calls.append(projection)
                return {
                    "verified": True,
                    "evidence_refs": ["verifier:sibling-check"],
                }

            session.engineer_batch_verifier = verifier
            completed = adapter.handle_result(result)
            self.assertEqual(completed.status, "completed")
            self.assertTrue(completed.verified)
            self.assertEqual(len(calls), 1)
            self.assertEqual(
                set(completed.evidence_refs),
                {
                    "tool_success", "verifier:sibling-check",
                    "bundle-evidence-2",
                },
            )
            self.assertEqual(
                completed.binary_grade.task_id,
                bundles[0].engineer_envelope.task_id,
            )
            self.assertEqual(
                tuple(score.rubric_id
                      for score in completed.binary_grade.item_scores),
                ("exists",),
            )
            self.assertNotIn(
                "bundle-evidence-2",
                completed.binary_grade.to_dict()["evidence_refs"],
            )
            self.assertNotIn("grade", calls[0]["batches"][0]["children"][0])
            self.assertNotIn("tool_output", json.dumps(calls[0]))

            tampered = json.loads(json.dumps(batches[0]))
            tampered["children"][0]["grade"]["goal_id"] = "foreign-goal"
            batches[:] = [tampered]
            calls.clear()
            rejected = adapter.handle_result(result)
            self.assertEqual(rejected.status, "paused")
            self.assertEqual(rejected.reason, "awaiting_engineer_batch")
            self.assertFalse(rejected.verified)
            self.assertEqual(calls, [])

    def test_multi_bundle_parent_verifier_cannot_skip_sibling_evidence(self):
        with TemporaryDirectory() as tmp:
            (session, bundles, _bundle_set, adapter,
             result, batches, accepted_batch) = (
                self._multi_bundle_adapter_fixture(tmp))
            session.goal_verifier = lambda _result: {
                "verified": True,
                "evidence_refs": ["tool_success"],
            }
            batches.clear()

            waiting = adapter.handle_result(result)
            self.assertEqual(waiting.status, "paused")
            self.assertEqual(waiting.reason, "awaiting_engineer_batch")
            self.assertFalse(waiting.verified)
            self.assertEqual(waiting.binary_grade.status, "accepted")
            self.assertEqual(
                waiting.binary_grade.task_id,
                bundles[0].engineer_envelope.task_id,
            )

            batches.append(accepted_batch)
            completed = adapter.handle_result(result)
            self.assertEqual(completed.status, "completed")
            self.assertTrue(completed.verified)
            self.assertEqual(
                set(completed.evidence_refs),
                {"tool_success", "bundle-evidence-1", "bundle-evidence-2"},
            )
            self.assertEqual(
                completed.binary_grade.task_id,
                bundles[0].engineer_envelope.task_id,
            )
            self.assertEqual(
                completed.binary_grade.evidence_refs, ("tool_success",))

    def test_multi_bundle_batch_verifier_can_close_parent_verifier_obligation(self):
        with TemporaryDirectory() as tmp:
            (session, bundles, _bundle_set, adapter,
             result, _batches, _accepted_batch) = (
                self._multi_bundle_adapter_fixture(
                    tmp,
                    parent_required=("verifier:parent-check",),
                    sibling_required=(
                        "verifier:parent-check", "bundle-evidence-2",
                    ),
                ))

            waiting = adapter.handle_result(result)
            self.assertEqual(waiting.status, "paused")
            self.assertEqual(waiting.reason, "awaiting_verification")
            self.assertFalse(waiting.verified)
            self.assertIsNone(waiting.binary_grade)

            session.engineer_batch_verifier = lambda _projection: {
                "verified": True,
                "evidence_refs": ["verifier:parent-check"],
                "parent_task_id": bundles[0].engineer_envelope.task_id,
            }
            completed = adapter.handle_result(result)

            self.assertEqual(completed.status, "completed")
            self.assertTrue(completed.verified)
            self.assertEqual(
                set(completed.evidence_refs),
                {"verifier:parent-check", "bundle-evidence-2"},
            )
            self.assertEqual(
                completed.binary_grade.task_id,
                bundles[0].engineer_envelope.task_id,
            )
            self.assertEqual(
                completed.binary_grade.evidence_refs,
                ("verifier:parent-check",),
            )
            self.assertEqual(
                tuple(score.rubric_id
                      for score in completed.binary_grade.item_scores),
                ("exists",),
            )

    def test_multi_bundle_required_verifier_ref_must_reach_final_evidence(self):
        with TemporaryDirectory() as tmp:
            (session, bundles, _bundle_set, adapter,
             result, batches, _accepted_batch) = (
                self._multi_bundle_adapter_fixture(tmp))
            parent = bundles[0]
            envelope = replace(
                parent.engineer_envelope,
                required_evidence=("tool_success", "verifier:required-check"),
                envelope_hash="",
            )
            parent = GoalContractBundle(
                parent.intent_slice, envelope, parent.context_handoff)
            session.goal_contract_bundle_set = GoalContractBundleSet(
                (parent, *bundles[1:]))
            adapter.contract_bundle = parent
            batches[0]["bundle_set_hash"] = (
                session.goal_contract_bundle_set.bundle_set_hash)
            session._goal_proposal["bundle_set_hash"] = (
                session.goal_contract_bundle_set.bundle_set_hash)
            session.engineer_batch_verifier = lambda _projection: {
                "verified": True, "evidence_refs": ["bundle-evidence-1"],
            }

            decision = adapter.handle_result(result)

            self.assertEqual(decision.status, "paused")
            self.assertEqual(decision.reason, "awaiting_verification")
            self.assertFalse(decision.verified)
            self.assertIsNotNone(decision.binary_grade)
            self.assertEqual(decision.binary_grade.status, "accepted")
            self.assertNotIn("verifier:required-check", decision.evidence_refs)

    def test_multi_bundle_over_limit_sibling_evidence_is_bounded_on_verifier_refusal(self):
        with TemporaryDirectory() as tmp:
            (session, bundles, _bundle_set, adapter,
             result, batches, accepted_batch) = (
                self._multi_bundle_adapter_fixture(tmp))
            mutated = json.loads(json.dumps(accepted_batch))
            for index, child in enumerate(mutated["children"], start=1):
                bundle = bundles[index]
                required = bundle.engineer_envelope.required_evidence[0]
                refs = tuple(sorted({
                    required,
                    *(f"sibling-overflow-{index}-{offset}" for offset in range(40)),
                }))
                grade = BinaryGrade.from_envelope(
                    bundle.engineer_envelope,
                    (BinaryScore("exists", 1, refs),),
                    "automated_check",
                )
                receipt = EngineerReceipt.issue(
                    batch_id=mutated["batch_id"],
                    child_id=child["child_id"],
                    envelope=bundle.engineer_envelope,
                    status="completed",
                    grade=grade,
                )
                child["grade"] = grade.to_dict()
                child["receipt_hash"] = receipt.receipt_hash
                child["receipt_authority"] = receipt.authority
            batches[:] = [mutated]
            session.engineer_batch_verifier = lambda _projection: {
                "verified": False, "evidence_refs": [],
            }

            decision = adapter.handle_result(result)

            self.assertEqual(decision.status, "paused")
            self.assertEqual(decision.reason, "awaiting_verification")
            self.assertFalse(decision.verified)
            self.assertEqual(decision.evidence_refs, ())

    def test_multi_bundle_sibling_tool_success_cannot_synthesize_parent_grade(self):
        with TemporaryDirectory() as tmp:
            (session, _bundles, _bundle_set, adapter,
             result, _batches, _accepted_batch) = (
                self._multi_bundle_adapter_fixture(
                    tmp,
                    parent_required=("tool_success",),
                    sibling_required=(
                        "tool_success", "bundle-evidence-2",
                    ),
                ))
            result = replace(result, tool_calls=(), tool_results=())
            session.goal_verifier = lambda _result: {
                "verified": True, "evidence_refs": ["tool_success"],
            }

            decision = adapter.handle_result(result)

            self.assertEqual(decision.status, "paused")
            self.assertEqual(decision.reason, "awaiting_verification")
            self.assertFalse(decision.verified)
            self.assertIsNone(decision.binary_grade)
            self.assertNotEqual(
                getattr(decision.binary_grade, "status", None), "accepted")

    def test_multi_bundle_sibling_verifier_ref_cannot_synthesize_parent_grade(self):
        with TemporaryDirectory() as tmp:
            (session, _bundles, _bundle_set, adapter,
             result, _batches, _accepted_batch) = (
                self._multi_bundle_adapter_fixture(
                    tmp,
                    parent_required=("verifier:parent-check",),
                    sibling_required=(
                        "verifier:parent-check", "bundle-evidence-2",
                    ),
                ))
            result = replace(result, tool_calls=(), tool_results=())
            session.engineer_batch_verifier = lambda _projection: {
                "verified": True,
                "evidence_refs": ["verifier:parent-check"],
            }

            decision = adapter.handle_result(result)

            self.assertEqual(decision.status, "paused")
            self.assertEqual(decision.reason, "awaiting_verification")
            self.assertFalse(decision.verified)
            self.assertIsNone(decision.binary_grade)

    def test_multi_bundle_foreign_proposal_blocks_adapter_and_recovery(self):
        with TemporaryDirectory() as tmp:
            (_routing_session, _bundles, _bundle_set, adapter,
             result, _batches, accepted_batch) = (
                self._multi_bundle_adapter_fixture(tmp))
            accepted_batch["proposal_id"] = "foreign-proposal"

            decision = adapter.handle_result(result)

            self.assertNotEqual(decision.status, "completed")

            profile = self._engineer_profile()
            parent = self._bundle(
                "foreign-proposal-parent", profile,
                step_id="foreign-proposal-parent-step",
                path="workspace/foreign-proposal-parent.txt",
                intent_id="foreign-proposal-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"foreign-proposal-sibling-{index}", profile,
                    step_id=f"foreign-proposal-step-{index}",
                    path=f"workspace/foreign-proposal-sibling-{index}.txt",
                    intent_id=f"foreign-proposal-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                parent_grade = self._multi_bundle_grade(
                    parent, "tool_success")
                self._persist_parent_goal_projection(
                    session, parent,
                    status="paused", phase="verification",
                    next_action="verify",
                    reason="awaiting_engineer_batch",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs,
                )
                completed = self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "foreign-proposal-batch")
                foreign = json.loads(json.dumps(completed))
                foreign["proposal_id"] = "foreign-proposal"

                with patch.object(
                        session.store, "list_engineer_batches",
                        return_value=[foreign]):
                    recovered = session.goal_action({
                        "action": "recover", "owner": "foreign-proposal",
                    })

                self.assertFalse(recovered["ok"])
                self.assertEqual(
                    recovered["error_code"],
                    "engineer_batch_verification_incomplete",
                )
                self.assertNotEqual(recovered["goal"]["status"], "completed")
            finally:
                session.close()

    def test_recovery_downgrades_multi_bundle_evidence_overflow(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "overflow-parent", profile,
                step_id="overflow-parent-step",
                path="workspace/overflow-parent.txt",
                intent_id="overflow-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"overflow-sibling-{index}", profile,
                    step_id=f"overflow-step-{index}",
                    path=f"workspace/overflow-sibling-{index}.txt",
                    intent_id=f"overflow-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                parent_grade = self._multi_bundle_grade(
                    parent, "tool_success")
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="completed", phase="done",
                    next_action="", reason="verified",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs,
                )
                completed = self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "overflow-batch")
                mutated = json.loads(json.dumps(completed))
                for index, child in enumerate(mutated["children"]):
                    bundle = bundles[index]
                    required = bundle.engineer_envelope.required_evidence[0]
                    refs = tuple(sorted({
                        required,
                        *(f"overflow-{index}-{offset}"
                          for offset in range(30)),
                    }))
                    grade = BinaryGrade.from_envelope(
                        bundle.engineer_envelope,
                        (BinaryScore("exists", 1, refs),),
                        "automated_check",
                    )
                    receipt = EngineerReceipt.issue(
                        batch_id=mutated["batch_id"],
                        child_id=child["child_id"],
                        envelope=bundle.engineer_envelope,
                        status="completed",
                        grade=grade,
                    )
                    child["grade"] = grade.to_dict()
                    child["receipt_hash"] = receipt.receipt_hash
                    child["receipt_authority"] = receipt.authority

                with patch.object(
                        session.store, "list_engineer_batches",
                        return_value=[mutated]):
                    recovered = session.goal_action({
                        "action": "recover", "owner": "overflow-recovery",
                    })

                self.assertFalse(recovered["ok"])
                self.assertEqual(
                    recovered["error_code"],
                    "engineer_batch_verification_incomplete",
                )
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "paused")
                self.assertEqual(state.phase, "verification")
                self.assertEqual(state.reason, "awaiting_verification")
                self.assertEqual(state.last_grade.to_dict(), parent_grade.to_dict())
                self.assertLessEqual(len(state.evidence_refs), 64)
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "running",
                )
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "paused")
            finally:
                session.close()

    def test_recovery_downgrades_completed_multi_bundle_verifier_overflow_preserving_state_refs(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "verifier-overflow-parent", profile,
                step_id="verifier-overflow-parent-step",
                path="workspace/verifier-overflow-parent.txt",
                intent_id="verifier-overflow-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"verifier-overflow-sibling-{index}", profile,
                    step_id=f"verifier-overflow-step-{index}",
                    path=f"workspace/verifier-overflow-sibling-{index}.txt",
                    intent_id=f"verifier-overflow-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                parent_refs = tuple(sorted((
                    "tool_success",
                    *(f"parent-evidence-{index}" for index in range(32)),
                )))
                parent_grade = BinaryGrade.from_envelope(
                    parent.engineer_envelope,
                    (BinaryScore("exists", 1, parent_refs),),
                    "automated_check",
                )
                original_state_refs = tuple(
                    f"state-evidence-{index}" for index in range(32))
                self.assertLessEqual(len(parent_grade.evidence_refs), 64)
                self.assertLessEqual(len(original_state_refs), 64)
                self.assertGreater(
                    len(set(parent_grade.evidence_refs)
                        | set(original_state_refs)), 64)
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="completed", phase="done",
                    next_action="", reason="verified",
                    last_grade=parent_grade,
                    evidence_refs=original_state_refs,
                )
                self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "verifier-overflow-batch")

                verifier_calls = []

                def verifier(_projection):
                    verifier_calls.append(1)
                    return {"verified": False, "evidence_refs": []}

                session.engineer_batch_verifier = verifier
                completion_statuses = []

                def evaluate_completion(*args, **kwargs):
                    completion = _evaluate_multi_bundle_completion(
                        *args, **kwargs)
                    completion_statuses.append(
                        None if completion is None else completion.status)
                    return completion

                with patch(
                        "harness.tools.web_chat.server._evaluate_multi_bundle_completion",
                        side_effect=evaluate_completion):
                    recovered = session.goal_action({
                        "action": "recover", "owner": "verifier-overflow",
                    })

                self.assertIn("awaiting_verification", completion_statuses)
                self.assertEqual(verifier_calls, [1])
                self.assertFalse(recovered["ok"])
                self.assertEqual(
                    recovered["error_code"],
                    "engineer_batch_verification_incomplete",
                )
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "paused")
                self.assertEqual(state.phase, "verification")
                self.assertEqual(state.next_action, "verify")
                self.assertEqual(state.reason, "awaiting_verification")
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())
                self.assertLessEqual(len(state.evidence_refs), 64)
                self.assertEqual(set(state.evidence_refs),
                                 set(original_state_refs))
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "running",
                )
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "paused")
            finally:
                session.close()

    def test_recovery_preserves_rejected_parent_grade_when_web_projection_is_stale_completed(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "rejected-parent", profile,
                step_id="rejected-parent-step",
                path="workspace/rejected-parent.txt",
                intent_id="rejected-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"rejected-sibling-{index}", profile,
                    step_id=f"rejected-step-{index}",
                    path=f"workspace/rejected-sibling-{index}.txt",
                    intent_id=f"rejected-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                rejected_parent = BinaryGrade.from_envelope(
                    parent.engineer_envelope,
                    (BinaryScore("exists", 0, ()),),
                    "automated_check",
                )
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_verification",
                    last_grade=rejected_parent,
                )
                with session.lock:
                    session._goal.update(
                        status="completed", phase="done", next_action="",
                        reason="verified", can_resume=False)
                    self.assertTrue(session._persist_goal_locked())
                self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "rejected-parent-batch")
                session.engineer_batch_verifier = lambda _projection: {
                    "verified": True, "evidence_refs": ["tool_success"],
                }

                recovered = session.goal_action({
                    "action": "recover", "owner": "rejected-parent",
                })

                self.assertFalse(recovered["ok"])
                self.assertEqual(
                    recovered["error_code"],
                    "engineer_batch_verification_incomplete",
                )
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "paused")
                self.assertEqual(state.phase, "verification")
                self.assertEqual(state.reason, "awaiting_verification")
                self.assertEqual(
                    state.last_grade.to_dict(), rejected_parent.to_dict())
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "running",
                )
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "paused")
            finally:
                session.close()

    def test_waiting_multi_bundle_without_parent_grade_finalizes_late_batch(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "late-no-grade-parent", profile,
                step_id="late-no-grade-parent-step",
                path="workspace/late-no-grade-parent.txt",
                intent_id="late-no-grade-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"late-no-grade-sibling-{index}", profile,
                    step_id=f"late-no-grade-step-{index}",
                    path=f"workspace/late-no-grade-sibling-{index}.txt",
                    intent_id=f"late-no-grade-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="paused", phase="verification",
                    next_action="verify", reason="awaiting_engineer_batch")
                session.engineer_batch_verifier = lambda _projection: {
                    "verified": True, "evidence_refs": ["tool_success"],
                }
                self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "late-no-grade-batch")

                self.assertTrue(session._finalize_verified_engineer_goal())

                snapshot = session.store.get_goal_snapshot(parent_task_id)
                state = GoalState.from_dict(snapshot["state"])
                self.assertEqual(state.status, "completed")
                self.assertIsNotNone(state.last_grade)
                self.assertEqual(state.last_grade.status, "accepted")
                self.assertEqual(
                    json.loads(
                        (session.journal_dir / "goal-state.json").read_text(
                            encoding="utf-8"))["last_grade"]["status"],
                    "accepted",
                )
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "completed",
                )
            finally:
                session.close()

    def test_completed_multi_bundle_snapshot_without_parent_grade_downgrades(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "completed-no-grade-parent", profile,
                step_id="completed-no-grade-parent-step",
                path="workspace/completed-no-grade-parent.txt",
                intent_id="completed-no-grade-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"completed-no-grade-sibling-{index}", profile,
                    step_id=f"completed-no-grade-step-{index}",
                    path=f"workspace/completed-no-grade-sibling-{index}.txt",
                    intent_id=f"completed-no-grade-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                self._persist_approved_batch_proposal(session, bundles)
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="completed", phase="done", next_action="",
                    reason="verified")

                recovered = session.goal_action({
                    "action": "recover", "owner": "completed-no-grade",
                })

                self.assertFalse(recovered["ok"])
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "paused")
                self.assertEqual(state.phase, "verification")
                self.assertEqual(state.reason, "awaiting_verification")
                self.assertIsNone(state.last_grade)
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "running",
                )
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "paused")
                self.assertIsNone(
                    json.loads(
                        (session.journal_dir / "goal-state.json").read_text(
                            encoding="utf-8"))["last_grade"])
            finally:
                session.close()

    def test_multi_bundle_entry_points_require_sibling_verifier_capability(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                parent, _sibling, proposal = (
                    self._multi_bundle_capability_fixture(
                        session, task_prefix="capability-entry"))
                session._goal = None

                with patch.object(
                        session, "_start_durable_goal",
                        side_effect=AssertionError("missing verifier started Goal")):
                    start_blocked = session.goal_action({
                        "action": "start",
                        "proposal_id": proposal["proposal_id"],
                        "objective": parent.intent_slice.objective,
                        "acceptance": parent.intent_slice.acceptance,
                    })
                self.assertFalse(start_blocked["ok"])
                self.assertEqual(
                    start_blocked["error_code"], "verifier_required")
                self.assertIsNone(session._goal)

                session._goal = {
                    "goal_id": parent.engineer_envelope.goal_id,
                    "objective": parent.intent_slice.objective,
                    "acceptance": parent.intent_slice.acceptance,
                    "status": "paused", "phase": "verification",
                    "next_action": "verify", "generation": 1,
                    "can_resume": True, "reason": "awaiting_engineer_batch",
                    "contract_bound": True,
                    "intent_hash": parent.intent_hash,
                    "envelope_hash": parent.envelope_hash,
                    "handoff_id": parent.handoff_id,
                }
                with patch.object(
                        session, "_start_durable_goal",
                        side_effect=AssertionError("missing verifier resumed Goal")):
                    resume_blocked = session.goal_action({
                        "action": "resume", "message": "continue",
                    })
                self.assertFalse(resume_blocked["ok"])
                self.assertEqual(
                    resume_blocked["error_code"], "verifier_required")
                self.assertEqual(session._goal["generation"], 1)
                self.assertEqual(session._goal["status"], "paused")

                with patch.object(
                        session, "_publish_goal_svip_blocked",
                        return_value=None):
                    accepted, error = session._start_durable_goal("continue")
                self.assertFalse(accepted)
                self.assertIn("verifier", error)
                self.assertEqual(session._goal["status"], "paused")
            finally:
                session.close()

    def test_multi_bundle_manual_reconcile_requires_sibling_verifier_capability(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                parent, _sibling, _proposal = (
                    self._multi_bundle_capability_fixture(
                        session, task_prefix="capability-reconcile"))
                task_id = parent.engineer_envelope.task_id
                checkpoint = "cp-multi-reconcile-verifier"
                session.store.create_task(
                    session.session_id, task_id,
                    f"web-goal-request:{session.session_id}:"
                    f"{parent.engineer_envelope.goal_id}",
                    {"max_tokens": 1000}, status="needs_reconciliation",
                    checkpoint_ref=checkpoint)
                state = GoalState(
                    status="needs_reconciliation",
                    goal_id=parent.engineer_envelope.goal_id,
                    objective=parent.intent_slice.objective,
                    acceptance=parent.intent_slice.acceptance,
                    phase="reconciliation", next_action="reconcile",
                    reason="runtime_start_intent",
                    intent_hash=parent.intent_hash,
                    envelope_hash=parent.envelope_hash,
                    handoff_id=parent.handoff_id,
                    task_id=task_id, task_generation=1,
                    pending_task_start={
                        "task_id": task_id, "generation": 1,
                        "checkpoint_ref": checkpoint,
                        "reason": "runtime_start_intent",
                    },
                )
                (session.journal_dir / "goal-state.json").write_text(
                    json.dumps(state.to_dict(), ensure_ascii=False),
                    encoding="utf-8")
                session._goal = {
                    "goal_id": parent.engineer_envelope.goal_id,
                    "generation": 1, "contract_bound": True,
                    "status": "needs_reconciliation",
                    "phase": "reconciliation",
                    "next_action": "reconcile", "can_resume": False,
                    "reason": "runtime_start_intent",
                    "objective": parent.intent_slice.objective,
                    "acceptance": parent.intent_slice.acceptance,
                    "task_id": task_id,
                    "task_status": "needs_reconciliation",
                    "task_generation": 1,
                    "intent_hash": parent.intent_hash,
                    "envelope_hash": parent.envelope_hash,
                    "handoff_id": parent.handoff_id,
                }

                blocked = session.goal_action({
                    "action": "continue_after_reconciliation",
                    "confirmed": True,
                    "evidence": "operator confirmed read-only result",
                })

                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["error_code"], "verifier_required")
                self.assertEqual(
                    session.store.get_task(task_id)["status"],
                    "needs_reconciliation",
                )
                self.assertEqual(
                    GoalState.from_dict(json.loads(
                        (session.journal_dir / "goal-state.json").read_text(
                            encoding="utf-8"))).to_dict(),
                    state.to_dict(),
                )
            finally:
                session.close()

    def test_late_multi_bundle_batch_finalizes_from_parent_last_grade(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "late-multi-parent", profile,
                step_id="late-multi-parent-step",
                path="workspace/late-parent.txt",
                intent_id="late-multi-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"late-multi-sibling-{index}", profile,
                    step_id=f"late-multi-step-{index}",
                    path=f"workspace/late-sibling-{index}.txt",
                    intent_id=f"late-multi-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            model = _FakeModel()
            session = ChatSession(
                Path(tmp), adapter=model, executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                parent_grade = self._multi_bundle_grade(
                    parent, "tool_success")
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="paused", phase="verification",
                    next_action="verify",
                    reason="awaiting_engineer_batch",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs,
                )
                self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "late-multi-batch")

                self.assertTrue(session._finalize_verified_engineer_goal())

                snapshot = session.store.get_goal_snapshot(parent_task_id)
                self.assertIsNotNone(snapshot)
                state = GoalState.from_dict(snapshot["state"])
                self.assertEqual(state.status, "completed")
                self.assertEqual(state.reason, "verified")
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())
                self.assertEqual(
                    state.evidence_refs,
                    ("bundle-evidence-1", "bundle-evidence-2",
                     "tool_success"),
                )
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "completed",
                )
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "completed")
                self.assertEqual(model.calls, 0)
            finally:
                session.close()

    def test_late_multi_bundle_goal_enforces_batch_verifier_gate(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "late-gate-parent", profile,
                step_id="late-gate-parent-step",
                path="workspace/late-gate-parent.txt",
                intent_id="late-gate-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = (
                self._bundle(
                    "late-gate-sibling-1", profile,
                    step_id="late-gate-step-1",
                    path="workspace/late-gate-sibling-1.txt",
                    intent_id="late-gate-intent-1",
                    required_evidence=("verifier:sibling-check",),
                ),
                self._bundle(
                    "late-gate-sibling-2", profile,
                    step_id="late-gate-step-2",
                    path="workspace/late-gate-sibling-2.txt",
                    intent_id="late-gate-intent-2",
                    required_evidence=("bundle-evidence-2",),
                ),
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                parent_grade = self._multi_bundle_grade(
                    parent, "tool_success")
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="paused", phase="verification",
                    next_action="verify",
                    reason="awaiting_verification",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs,
                )
                self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "late-gate-batch")

                self.assertFalse(
                    session._finalize_verified_engineer_goal())
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "paused")
                self.assertEqual(state.reason, "awaiting_verification")
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())

                session.engineer_batch_verifier = lambda _projection: {
                    "verified": False, "evidence_refs": [],
                }
                self.assertFalse(
                    session._finalize_verified_engineer_goal())
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "running",
                )

                session.engineer_batch_verifier = lambda _projection: {
                    "verified": True,
                    "evidence_refs": ["verifier:sibling-check"],
                }
                self.assertTrue(
                    session._finalize_verified_engineer_goal())
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "completed")
                self.assertEqual(
                    set(state.evidence_refs),
                    {
                        "tool_success", "verifier:sibling-check",
                        "bundle-evidence-2",
                    },
                )
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())
            finally:
                session.close()

    def test_recovery_downgrades_incomplete_completed_multi_bundle_snapshot(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "snapshot-multi-parent", profile,
                step_id="snapshot-multi-parent-step",
                path="workspace/snapshot-parent.txt",
                intent_id="snapshot-multi-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"snapshot-multi-sibling-{index}", profile,
                    step_id=f"snapshot-multi-step-{index}",
                    path=f"workspace/snapshot-sibling-{index}.txt",
                    intent_id=f"snapshot-multi-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                proposal = self._persist_approved_batch_proposal(
                    session, bundles)
                parent_grade = self._multi_bundle_grade(
                    parent, "tool_success")
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="completed", phase="done",
                    next_action="", reason="verified",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs,
                )

                recovered = session.goal_action({
                    "action": "recover", "owner": "snapshot-multi",
                })

                self.assertFalse(recovered["ok"])
                self.assertEqual(
                    recovered["error_code"],
                    "engineer_batch_verification_incomplete",
                )
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "paused")
                self.assertEqual(state.phase, "verification")
                self.assertEqual(state.next_action, "verify")
                self.assertEqual(state.reason, "awaiting_engineer_batch")
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "running",
                )
                self.assertEqual(
                    session.goal_snapshot()["goal"]["status"], "paused")

                self._persist_completed_multi_bundle_batch(
                    session, bundles, proposal, "snapshot-multi-batch")
                self.assertTrue(session._finalize_verified_engineer_goal())

                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "completed")
                self.assertEqual(state.reason, "verified")
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())
                self.assertEqual(
                    state.evidence_refs,
                    ("bundle-evidence-1", "bundle-evidence-2",
                     "tool_success"),
                )
            finally:
                session.close()

    def test_recovery_continues_after_normalizing_waiting_multi_bundle_reason(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "waiting-multi-parent", profile,
                step_id="waiting-multi-parent-step",
                path="workspace/waiting-parent.txt",
                intent_id="waiting-multi-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"waiting-multi-sibling-{index}", profile,
                    step_id=f"waiting-multi-step-{index}",
                    path=f"workspace/waiting-sibling-{index}.txt",
                    intent_id=f"waiting-multi-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            session = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor())
            try:
                self._persist_approved_batch_proposal(session, bundles)
                parent_grade = self._multi_bundle_grade(
                    parent, "tool_success")
                parent_task_id = self._persist_parent_goal_projection(
                    session, parent,
                    status="paused", phase="verification",
                    next_action="verify",
                    reason="awaiting_verification",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs,
                )
                session.engineer_batch_verifier = lambda _projection: {
                    "verified": True, "evidence_refs": ["tool_success"],
                }

                with patch.object(
                        session, "recover_session",
                        return_value={
                            "ok": True,
                            "recovery": {"kind": "session"},
                        }) as recover, patch.object(
                            session, "_start_durable_goal",
                            return_value=(True, "")) as starter:
                    recovered = session.goal_action({
                        "action": "recover", "owner": "multi-waiting",
                    })

                self.assertTrue(recovered["ok"])
                recover.assert_called_once_with()
                starter.assert_called_once_with(
                    parent.intent_slice.objective, resume=True)
                state = GoalState.from_dict(
                    session.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.status, "paused")
                self.assertEqual(state.reason, "awaiting_engineer_batch")
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())
                self.assertEqual(
                    state.evidence_refs, parent_grade.evidence_refs)
            finally:
                session.close()

    def test_restart_recovery_finalizes_multi_bundle_from_sqlite_evidence(self):
        with TemporaryDirectory() as tmp:
            profile = self._engineer_profile()
            parent = self._bundle(
                "restart-multi-parent", profile,
                step_id="restart-multi-parent-step",
                path="workspace/restart-parent.txt",
                intent_id="restart-multi-parent-intent",
                required_evidence=("tool_success",),
            )
            siblings = tuple(
                self._bundle(
                    f"restart-multi-sibling-{index}", profile,
                    step_id=f"restart-multi-step-{index}",
                    path=f"workspace/restart-sibling-{index}.txt",
                    intent_id=f"restart-multi-intent-{index}",
                    required_evidence=(f"bundle-evidence-{index}",),
                )
                for index in (1, 2)
            )
            bundles = (parent, *siblings)
            parent_grade = self._multi_bundle_grade(parent, "tool_success")
            first = ChatSession(
                Path(tmp), adapter=_FakeModel(), executor=_FakeExecutor(),
                session_id="restart-multi-session")
            try:
                proposal = self._persist_approved_batch_proposal(
                    first, bundles)
                parent_task_id = self._persist_parent_goal_projection(
                    first, parent,
                    status="paused", phase="verification",
                    next_action="verify",
                    reason="awaiting_engineer_batch",
                    last_grade=parent_grade,
                    evidence_refs=parent_grade.evidence_refs,
                )
                self._persist_completed_multi_bundle_batch(
                    first, bundles, proposal, "restart-multi-batch")
            finally:
                first.close()

            model = _FakeModel()
            reopened = ChatSession(
                Path(tmp), adapter=model, executor=_FakeExecutor(),
                session_id="restart-multi-session")
            try:
                with patch.object(
                        reopened, "recover_session",
                        side_effect=AssertionError("model recovery")), \
                     patch.object(
                         reopened, "_start_durable_goal",
                         side_effect=AssertionError("new Goal run")):
                    result = reopened.goal_action({
                        "action": "recover", "owner": "multi-restart",
                    })
                self.assertTrue(result["ok"])
                self.assertTrue(result["reconciled"])
                self.assertEqual(result["goal"]["status"], "completed")
                self.assertEqual(result["goal"]["reason"], "verified")
                state = GoalState.from_dict(
                    reopened.store.get_goal_snapshot(parent_task_id)["state"])
                self.assertEqual(state.last_grade.to_dict(),
                                 parent_grade.to_dict())
                self.assertEqual(
                    state.evidence_refs,
                    ("bundle-evidence-1", "bundle-evidence-2",
                     "tool_success"),
                )
                self.assertEqual(
                    reopened.store.get_task(parent_task_id)["status"],
                    "completed",
                )
                self.assertEqual(model.calls, 0)
            finally:
                reopened.close()

    def test_recover_reports_visible_completed_multi_bundle_state_after_finalize_race(self):
        with TemporaryDirectory() as tmp:
            session, _parent_task_id, _parent_grade = (
                self._completed_multi_bundle_goal_fixture(tmp))
            try:
                self.assertTrue(session._finalize_verified_engineer_goal())
                with session.lock:
                    session._goal.update(
                        status="completed", phase="done", reason="verified",
                        can_resume=False)
                with patch.object(
                        session, "_recover_completed_goal_snapshot",
                        return_value=None), patch.object(
                        session, "_finalize_verified_engineer_goal",
                        return_value=False):
                    recovered = session.goal_action({
                        "action": "recover", "owner": "race-probe",
                    })
                self.assertTrue(recovered["ok"])
                self.assertEqual(
                    recovered["recovery"], {
                        "kind": "engineer_batch_verifier",
                        "status": "completed",
                    })
            finally:
                session.close()

    def test_multi_bundle_completion_matches_sqlite_and_json_revision(self):
        with TemporaryDirectory() as tmp:
            session, parent_task_id, _parent_grade = (
                self._completed_multi_bundle_goal_fixture(tmp))
            try:
                self.assertTrue(session._finalize_verified_engineer_goal())

                snapshot = session.store.get_goal_snapshot(parent_task_id)
                durable = json.loads(
                    (session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(snapshot["state"]["status"], "completed")
                self.assertEqual(
                    snapshot["state"]["revision"], durable["revision"])
                self.assertEqual(snapshot["revision"], durable["revision"])
            finally:
                session.close()

    def test_multi_bundle_completion_accepts_runtime_task_generation_advance(self):
        with TemporaryDirectory() as tmp:
            session, parent_task_id, parent_grade = (
                self._completed_multi_bundle_goal_fixture(tmp))
            try:
                renewed = session.store.renew_task_generation(
                    parent_task_id, status="running")
                self.assertEqual(renewed["generation"], 2)
                snapshot = session.store.get_goal_snapshot(parent_task_id)
                state = GoalState.from_dict(snapshot["state"])
                state.task_generation = 2
                state.revision += 1
                self.assertTrue(
                    session.store.commit_task_turn_with_goal_snapshot(
                        parent_task_id, 2, "running", "cp-parent",
                        state.to_dict()))

                self.assertTrue(session._finalize_verified_engineer_goal())
                final_snapshot = session.store.get_goal_snapshot(parent_task_id)
                final_state = GoalState.from_dict(final_snapshot["state"])
                self.assertEqual(final_state.status, "completed")
                self.assertEqual(final_state.reason, "verified")
                self.assertEqual(final_state.task_generation, 2)
                self.assertEqual(final_state.last_grade.to_dict(),
                                 parent_grade.to_dict())
                self.assertEqual(
                    session.store.get_task(parent_task_id)["generation"], 2)
            finally:
                session.close()

    def test_multi_bundle_completion_retries_failed_projection_after_commit(self):
        with TemporaryDirectory() as tmp:
            session, parent_task_id, _parent_grade = (
                self._completed_multi_bundle_goal_fixture(tmp))
            try:
                before = json.loads(
                    (session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8"))
                with patch(
                        "harness.tools.web_chat.server."
                        "GoalController._replace_state_projection",
                        side_effect=OSError("projection write failed")), patch(
                        "harness.tools.web_chat.server."
                        "GoalController._write_state",
                        side_effect=OSError("projection write failed")):
                    first = session._reconcile_multi_bundle_engineer_goal()

                self.assertIsNone(first)
                committed = session.store.get_goal_snapshot(parent_task_id)
                self.assertEqual(committed["state"]["status"], "completed")
                self.assertEqual(
                    session.store.get_task(parent_task_id)["status"],
                    "completed",
                )
                durable = json.loads(
                    (session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(durable, before)

                self.assertEqual(
                    session._reconcile_multi_bundle_engineer_goal(),
                    "completed",
                )
                repaired = json.loads(
                    (session.journal_dir / "goal-state.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(
                    repaired,
                    session.store.get_goal_snapshot(parent_task_id)["state"],
                )
            finally:
                session.close()

    def test_load_goal_snapshot_uses_contract_bounded_evidence(self):
        for count, ref_length in (
                (32, 0), (33, 0), (64, 0), (33, 1024),
                (33, 1025), (65, 0)):
            with self.subTest(count=count, ref_length=ref_length), \
                    TemporaryDirectory() as tmp:
                session = ChatSession(
                    Path(tmp), adapter=_FakeModel(),
                    executor=_FakeExecutor(),
                )
                try:
                    profile = self._engineer_profile()
                    parent = self._bundle(
                        "evidence-load-parent", profile,
                        step_id="evidence-load-parent-step",
                        path="workspace/evidence-load-parent.txt",
                        intent_id="evidence-load-parent-intent",
                        required_evidence=("tool_success",),
                    )
                    stored_count = min(count, 64)
                    refs = tuple(
                        f"evidence-load-{index}"
                        for index in range(stored_count))
                    if ref_length in {1024, 1025}:
                        refs = (refs[0], "x" * 1024, *refs[2:])
                    self._persist_approved_batch_proposal(
                        session, (parent,))
                    self._persist_parent_goal_projection(
                        session, parent,
                        status="paused", phase="verification",
                        next_action="verify", reason="awaiting_verification",
                        evidence_refs=refs,
                    )
                    state_path = session.journal_dir / "goal-state.json"
                    if count == 65:
                        payload = json.loads(
                            state_path.read_text(encoding="utf-8"))
                        payload["evidence_refs"].append("evidence-load-65")
                        state_path.write_text(
                            json.dumps(payload), encoding="utf-8")
                    if ref_length == 1025:
                        payload = json.loads(
                            state_path.read_text(encoding="utf-8"))
                        payload["evidence_refs"][1] = "x" * 1025
                        state_path.write_text(
                            json.dumps(payload), encoding="utf-8")
                    with patch.object(
                            session, "_goal_path",
                            return_value=Path(tmp) / "missing-goal.json"):
                        loaded = session._load_goal_snapshot()
                    if count == 65 or ref_length == 1025:
                        self.assertIsNone(loaded)
                    else:
                        self.assertIsNotNone(loaded)
                        self.assertEqual(len(loaded["evidence_refs"]), count)
                        if ref_length == 1024:
                            self.assertIn("x" * 1024,
                                          loaded["evidence_refs"])
                finally:
                    session.close()


if __name__ == "__main__":
    unittest.main()
