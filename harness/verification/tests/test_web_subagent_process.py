"""Spawned Web subagents use parent-owned tool, policy, and journal brokers."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from typing_extensions import Annotated

from pydantic import AfterValidator, BaseModel, Field

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import ModelResponse, PromptProfile, ToolCall, ToolResult
from oi_core.engineer_envelope import BinaryRubric, EngineerTaskEnvelope
from oi_core.intent_contract import IntentSlice
from oi_core.policy import (
    AllowAllPolicy, PolicyAction, PolicyDecision, PolicyRequest,
    arguments_digest,
)
from oi_core.tasks.process_worker_api import from_wire, to_wire, tool_specs_to_wire
from oi_core.model_capabilities import CapabilitySource, ModelCapabilities
from oi_core.tools import ToolEffect, ToolInputContract, ToolSpec
from harness.tools.subagent_process_broker import ParentSubagentBroker
from harness.tools.web_chat.process_subagent import build_engineer_worker, build_worker
from harness.tools.web_chat.prompt_profiles import sha256_utf8
from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.web_chat.server import ChatSession
from harness.tools.web_chat.subagents import SUBAGENT_INSTRUCTION, WebSubagentBridge
from harness.tools.web_chat.tools import WebToolExecutor
from oi_core.tasks.subagent import SubagentRequest


class _CountArguments(BaseModel):
    count: int = Field(strict=True, ge=3)


def _raise_preflight_validator(_value):
    raise RuntimeError("validator-private-detail")


class _ToolFieldArguments(BaseModel):
    tool: str


class _FailingArguments(BaseModel):
    count: Annotated[int, AfterValidator(_raise_preflight_validator)]


class _RecordingPolicy(AllowAllPolicy):
    def __init__(self):
        super().__init__()
        self.calls = []

    def authorize(self, request):
        self.calls.append((request.call.name, request.call.id))
        return super().authorize(request)


class _DigestRecordingPolicy(_RecordingPolicy):
    def __init__(self):
        super().__init__()
        self.argument_digests = []

    def authorize(self, request):
        self.argument_digests.append(arguments_digest(request.call))
        return super().authorize(request)


class _CaptureExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, call):
        self.calls.append(call)
        return ToolResult(call.id, call.name, "captured", "completed")


class _RecordingExecutor(WebToolExecutor):
    def __init__(self, workspace):
        super().__init__(workspace)
        self.calls = []
        self.arguments = []

    def execute_with_cancel(self, call, cancel_event):
        self.calls.append(call.name)
        self.arguments.append(dict(call.arguments))
        return super().execute_with_cancel(call, cancel_event)


class WebSubagentProcessTests(unittest.TestCase):
    @staticmethod
    def _engineer_envelope():
        intent = IntentSlice(
            intent_id="intent-worker", parent_goal_id="goal-worker",
            parent_intent_hash="a" * 64, step_id="step-worker",
            objective="read the authorized file",
            authorization_scope=("workspace/a.txt",),
            prohibitions=("do not read other paths",),
            acceptance="return the file digest", generation=1,
        )
        return EngineerTaskEnvelope(
            task_id="task-worker", goal_id="goal-worker", generation=1,
            intent_slice=intent, tool_allowlist=("read_file",),
            path_allowlist=("workspace/a.txt",),
            acceptance_rubric=(BinaryRubric(
                "digest", "the authorized file digest is returned",
                ("tool_success",),
            ),), required_evidence=("tool_success",),
            report_schema="oi.engineer.report.v1",
            prompt_profile=PromptProfile(
                prompt_id="engineer.authorization_first", prompt_version="1",
                model_id="gpt-6.3-astra", task_types=("goal_engineer",),
                template_sha256=sha256_utf8("trusted engineer prompt"),
            ),
        )
    @staticmethod
    def _tool_payload(call, *, session_id="child", workspace="work",
                      preflight=None, previous_preflight=None):
        payload = {
            "call": to_wire(call),
            "session_id": session_id,
            "run_id": "child-run",
            "workspace": workspace,
        }
        if preflight is not None:
            payload["preflight"] = preflight
        if previous_preflight is not None:
            payload["previous_preflight"] = previous_preflight
        return payload

    @staticmethod
    def _parent_broker(spec, executor=None, policy=None, *, on_tool_result=None,
                       journal=None):
        return ParentSubagentBroker(
            child_id="child", session_id="child", workspace="work",
            tool_specs={spec.name: spec}, executor=executor or _CaptureExecutor(),
            policy=policy or _RecordingPolicy(), cancel_event=threading.Event(),
            journal=journal or (lambda: None), on_tool_result=on_tool_result)

    def test_contract_arguments_are_preflighted_before_policy_and_execution(self):
        spec = ToolSpec(
            "count_tool", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _RecordingPolicy()
        broker = self._parent_broker(spec, executor, policy)
        call = ToolCall("count-invalid", spec.name, {"count": 1})
        payload = self._tool_payload(call)

        result = from_wire(broker("tool", payload))
        preflight = broker("tool_preflight", payload)

        self.assertEqual(result.status, "rejected")
        self.assertFalse(preflight["ok"])
        self.assertEqual(preflight["call_id"], call.id)
        self.assertEqual(executor.calls, [])
        self.assertEqual(policy.calls, [])

    def test_preflight_normalizes_once_and_policy_executor_share_digest(self):
        normalizer_calls = []

        def increment_count(arguments):
            normalizer_calls.append(dict(arguments))
            return {**arguments, "count": arguments["count"] + 1}

        spec = ToolSpec(
            "count_tool",
            input_contract=ToolInputContract(_CountArguments, increment_count),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _DigestRecordingPolicy()
        broker = self._parent_broker(spec, executor, policy)
        call = ToolCall("count-normalized", spec.name, {"count": 2})
        preflight = broker("tool_preflight", self._tool_payload(call))

        self.assertTrue(preflight["ok"])
        normalized_call = from_wire(preflight["normalized_call"])
        self.assertEqual(dict(normalized_call.arguments), {"count": 3})
        payload = self._tool_payload(
            normalized_call, preflight=preflight["preflight"])
        result = from_wire(broker("tool", payload))

        self.assertEqual(result.status, "completed")
        self.assertEqual(dict(executor.calls[0].arguments), {"count": 3})
        self.assertEqual(len(normalizer_calls), 1)
        self.assertEqual(len(policy.argument_digests), 1)
        self.assertEqual(
            policy.argument_digests[0], arguments_digest(executor.calls[0]))

    def test_engineer_approval_callback_grants_policy_then_executes_once(self):
        spec = ToolSpec(
            "count_tool", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        callbacks = []

        class ApprovalPolicy:
            version = "approval-test"

            def authorize(self, request: PolicyRequest) -> PolicyDecision:
                return PolicyDecision(
                    PolicyAction.REQUIRE_APPROVAL, self.version, "test",
                    arguments_sha256=arguments_digest(request.call),
                    workspace=request.workspace, call_id=request.call.id,
                    tool_name=request.call.name,
                )

        def approve(run_id, call, decision, original_arguments):
            callbacks.append((run_id, call.id, dict(original_arguments)))
            return True

        broker = self._parent_broker(
            spec, executor=executor, policy=ApprovalPolicy(),
        )
        broker.on_approval = approve
        call = ToolCall("approval-once", spec.name, {"count": 3})
        preflight = broker("tool_preflight", self._tool_payload(call))
        normalized = from_wire(preflight["normalized_call"])
        payload = self._tool_payload(
            normalized, preflight=preflight["preflight"])

        decision = from_wire(broker("policy", payload))
        result = from_wire(broker("tool", payload))

        self.assertEqual(decision.action, PolicyAction.ALLOW)
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(len(executor.calls), 1)

    def test_engineer_approval_rejection_does_not_execute_tool(self):
        spec = ToolSpec(
            "count_tool", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()

        class ApprovalPolicy:
            version = "approval-test"

            def authorize(self, request: PolicyRequest) -> PolicyDecision:
                return PolicyDecision(
                    PolicyAction.REQUIRE_APPROVAL, self.version, "test",
                    arguments_sha256=arguments_digest(request.call),
                    workspace=request.workspace, call_id=request.call.id,
                    tool_name=request.call.name,
                )

        broker = self._parent_broker(
            spec, executor=executor, policy=ApprovalPolicy(),
        )
        broker.on_approval = lambda *_args: False
        call = ToolCall("approval-reject", spec.name, {"count": 3})
        preflight = broker("tool_preflight", self._tool_payload(call))
        normalized = from_wire(preflight["normalized_call"])
        payload = self._tool_payload(
            normalized, preflight=preflight["preflight"])

        result = from_wire(broker("tool", payload))

        self.assertEqual(result.status, "approval_required")
        self.assertEqual(executor.calls, [])

    def test_engineer_approval_waiter_is_woken_by_bridge_shutdown(self):
        class Hub:
            def publish(self, *_args, **_kwargs):
                return None

        class Session:
            messages = []
            pending_approvals = []
            hub = Hub()

        bridge = object.__new__(WebSubagentBridge)
        bridge.session = Session()
        bridge._lock = threading.RLock()
        bridge._engineer_approvals = {}
        call = ToolCall("approval-close", "write_file", {"path": "x"})
        decision = PolicyDecision(
            PolicyAction.REQUIRE_APPROVAL, "approval-test", "test",
            arguments_sha256="d" * 64, workspace="work",
            call_id=call.id, tool_name=call.name)
        outcome = []
        worker = threading.Thread(
            target=lambda: outcome.append(bridge._request_engineer_approval(
                "child", "run", call, decision, call.arguments)))
        worker.start()
        for _ in range(100):
            if bridge.pending_engineer_approvals():
                break
            threading.Event().wait(0.01)
        bridge._reject_engineer_approvals()
        worker.join(timeout=1)

        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome, [False])

    def test_engineer_approval_events_are_persisted_without_arguments(self):
        class Hub:
            def publish(self, *_args, **_kwargs):
                return None

        class Store:
            def __init__(self):
                self.events = []

            def append_ui_event(self, session_id, event):
                self.events.append((session_id, dict(event)))
                return dict(event)

        class Session:
            messages = []
            pending_approvals = []
            hub = Hub()
            session_id = "approval-events"

            def __init__(self):
                self.store = Store()

        session = Session()
        bridge = object.__new__(WebSubagentBridge)
        bridge.session = session
        bridge._lock = threading.RLock()
        bridge._engineer_approvals = {}
        call = ToolCall("approval-events-call", "write_file", {"path": "x"})
        decision = PolicyDecision(
            PolicyAction.REQUIRE_APPROVAL, "approval-test", "test",
            arguments_sha256="e" * 64, workspace="work",
            call_id=call.id, tool_name=call.name)
        outcome = []
        worker = threading.Thread(
            target=lambda: outcome.append(bridge._request_engineer_approval(
                "child", "run", call, decision, call.arguments)))
        worker.start()
        for _ in range(100):
            if bridge.pending_engineer_approvals():
                break
            threading.Event().wait(0.01)
        self.assertEqual(session.store.events[0][1]["kind"],
                         "engineer_approval_pending")
        self.assertNotIn("arguments", session.store.events[0][1])
        waiter = next(iter(bridge._engineer_approvals.values()))
        original_event = waiter["event"]

        class CheckingEvent:
            def wait(self, timeout=None):
                return original_event.wait(timeout)

            def set(self):
                self.assert_resolved_before_wakeup()
                original_event.set()

            def assert_resolved_before_wakeup(self):
                self_outer = session.store.events[-1][1]
                if self_outer["kind"] != "engineer_approval_resolved":
                    raise AssertionError("resolved event was not persisted first")

        waiter["event"] = CheckingEvent()
        resolved = bridge.resolve_engineer_approval(
            "run", call.id, approved=True)
        worker.join(timeout=1)
        self.assertTrue(resolved["ok"])
        self.assertEqual(outcome, [True])
        self.assertEqual(session.store.events[-1][1]["kind"],
                         "engineer_approval_resolved")

    def test_inactive_engineer_child_cannot_create_or_resolve_approval(self):
        class Hub:
            def publish(self, *_args, **_kwargs):
                return None

        class Session:
            messages = []
            pending_approvals = []
            hub = Hub()
            session_id = "inactive-engineer"
            store = None

        bridge = object.__new__(WebSubagentBridge)
        bridge.session = Session()
        bridge._lock = threading.RLock()
        bridge._engineer_approvals = {}
        bridge._active_engineer_children = set()
        call = ToolCall("inactive-call", "write_file", {"path": "x"})
        decision = PolicyDecision(
            PolicyAction.REQUIRE_APPROVAL, "approval-test", "test",
            arguments_sha256="f" * 64, workspace="work",
            call_id=call.id, tool_name=call.name)

        self.assertFalse(bridge._request_engineer_approval(
            "inactive-child", "run", call, decision, call.arguments))
        waiter = {
            "child_id": "inactive-child", "run_id": "run",
            "call_id": call.id, "tool_name": call.name,
            "arguments_sha256": "f" * 64,
            "event": threading.Event(), "approved": False,
        }
        bridge._engineer_approvals[('inactive-child', 'run', call.id)] = waiter
        resolved = bridge.resolve_engineer_approval("run", call.id, approved=True)
        self.assertEqual(resolved["error_code"], "engineer_child_inactive")
        self.assertFalse(waiter["event"].is_set())

    def test_finish_cleanup_wakes_late_engineer_approval_waiter(self):
        class Hub:
            def publish(self, *_args, **_kwargs):
                return None

        class Session:
            messages = []
            pending_approvals = []
            hub = Hub()
            session_id = "late-approval"
            store = None

        bridge = object.__new__(WebSubagentBridge)
        bridge.session = Session()
        bridge._lock = threading.RLock()
        bridge._engineer_approvals = {}
        bridge._active_engineer_children = {"late-child"}
        bridge._futures = {}
        bridge._child_adapters = {}
        bridge._child_workers = {}
        bridge._engineer_envelopes = {}
        bridge._engineer_batch_ids = {}
        bridge._engineer_tool_evidence_refs = {}
        bridge._engineer_tool_seen = set()
        call = ToolCall("late-call", "write_file", {"path": "x"})
        decision = PolicyDecision(
            PolicyAction.REQUIRE_APPROVAL, "approval-test", "test",
            arguments_sha256="1" * 64, workspace="work",
            call_id=call.id, tool_name=call.name)
        outcome = []
        worker = threading.Thread(
            target=lambda: outcome.append(bridge._request_engineer_approval(
                "late-child", "run", call, decision, call.arguments)))
        worker.start()
        for _ in range(100):
            if bridge.pending_engineer_approvals():
                break
            threading.Event().wait(0.01)
        bridge._finish_futures([], dispatcher=None,
                               scoped_cancel=False, clear_all=True)
        bridge._reject_engineer_approvals()
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome, [False])
        self.assertEqual(bridge.pending_engineer_approvals(), [])

    def test_preflight_receipt_cannot_dispatch_the_same_call_twice(self):
        spec = ToolSpec(
            "count_tool", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _RecordingPolicy()
        broker = self._parent_broker(spec, executor, policy)
        call = ToolCall("count-once", spec.name, {"count": 3})
        preflight = broker("tool_preflight", self._tool_payload(call))
        payload = self._tool_payload(
            from_wire(preflight["normalized_call"]), preflight=preflight["preflight"])

        first_result = from_wire(broker("tool", payload))
        repeated_preflight = broker("tool_preflight", self._tool_payload(call))
        replay_result = from_wire(broker("tool", payload))

        self.assertEqual(first_result.status, "completed")
        self.assertFalse(repeated_preflight["ok"])
        self.assertEqual(repeated_preflight["call_id"], call.id)
        self.assertEqual(replay_result.status, "rejected")
        self.assertEqual(len(policy.calls), 1)
        self.assertEqual(len(executor.calls), 1)

    def test_preflight_capacity_fails_closed_without_evicting_dispatched_ids(self):
        spec = ToolSpec(
            "count_tool", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _RecordingPolicy()
        broker = self._parent_broker(spec, executor, policy)
        first_call = None
        first_payload = None
        for index in range(128):
            call = ToolCall(f"capacity-{index}", spec.name, {"count": 3})
            preflight = broker("tool_preflight", self._tool_payload(call))
            self.assertTrue(preflight["ok"], preflight)
            if index == 0:
                first_call = call
                first_payload = self._tool_payload(
                    from_wire(preflight["normalized_call"]),
                    preflight=preflight["preflight"])
                self.assertEqual(
                    from_wire(broker("tool", first_payload)).status, "completed")

        overflow_call = ToolCall("capacity-overflow", spec.name, {"count": 3})
        overflow = broker("tool_preflight", self._tool_payload(overflow_call))
        repeated_first = broker("tool_preflight", self._tool_payload(first_call))
        replay = from_wire(broker("tool", first_payload))

        self.assertFalse(overflow["ok"])
        self.assertFalse(repeated_first["ok"])
        self.assertEqual(repeated_first["call_id"], first_call.id)
        self.assertEqual(replay.status, "rejected")
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(len(policy.calls), 1)

    def test_changed_arguments_require_a_new_preflight_and_policy_decision(self):
        spec = ToolSpec(
            "count_tool", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _RecordingPolicy()
        broker = self._parent_broker(spec, executor, policy)
        original = ToolCall("count-rewrite", spec.name, {"count": 3})
        first = broker("tool_preflight", self._tool_payload(original))
        original_payload = self._tool_payload(
            from_wire(first["normalized_call"]), preflight=first["preflight"])
        first_decision = from_wire(broker("policy", original_payload))
        self.assertEqual(first_decision.action.value, "allow")

        rewritten = ToolCall(original.id, original.name, {"count": 4})
        stale_payload = self._tool_payload(
            rewritten, preflight=first["preflight"])
        with self.assertRaisesRegex(ValueError, "preflight"):
            broker("policy", stale_payload)
        stale_result = from_wire(broker("tool", stale_payload))
        self.assertEqual(stale_result.status, "rejected")
        self.assertEqual(policy.calls, [(spec.name, original.id)])
        self.assertEqual(executor.calls, [])

        second = broker("tool_preflight", self._tool_payload(
            rewritten, previous_preflight=first["preflight"]))
        rewritten_payload = self._tool_payload(
            from_wire(second["normalized_call"]), preflight=second["preflight"])
        second_decision = from_wire(broker("policy", rewritten_payload))
        self.assertEqual(second_decision.action.value, "allow")
        final_result = from_wire(broker("tool", rewritten_payload))

        self.assertEqual(final_result.status, "completed")
        self.assertEqual(len(policy.calls), 3)
        self.assertEqual(dict(executor.calls[0].arguments), {"count": 4})

    def test_same_name_custom_contract_uses_the_parent_spec_instance(self):
        spec = ToolSpec(
            "read_file", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        broker = self._parent_broker(spec, executor)
        call = ToolCall("custom-read-file", spec.name, {"count": 3})
        preflight = broker("tool_preflight", self._tool_payload(call))

        self.assertTrue(preflight["ok"])
        payload = self._tool_payload(
            from_wire(preflight["normalized_call"]), preflight=preflight["preflight"])
        result = from_wire(broker("tool", payload))

        self.assertEqual(result.status, "completed")
        self.assertEqual(dict(executor.calls[0].arguments), {"count": 3})

    def test_custom_browser_name_uses_its_own_input_contract(self):
        spec = ToolSpec(
            "browser", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        broker = self._parent_broker(spec, executor)
        call = ToolCall("custom-browser", "browser", {"count": 3})

        preflight = broker("tool_preflight", self._tool_payload(call))
        prepared = from_wire(preflight["normalized_call"])
        payload = self._tool_payload(prepared, preflight=preflight["preflight"])
        result = from_wire(broker("tool", payload))

        self.assertTrue(preflight["ok"])
        self.assertEqual(result.status, "completed")
        self.assertEqual(dict(executor.calls[0].arguments), {"count": 3})

    def test_custom_tool_argument_name_is_not_treated_as_wire_control(self):
        spec = ToolSpec(
            "custom", input_contract=ToolInputContract(_ToolFieldArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        broker = self._parent_broker(spec, executor)
        call = ToolCall("custom-tool-field", "custom", {"tool": "payload"})

        preflight = broker("tool_preflight", self._tool_payload(call))
        payload = self._tool_payload(
            from_wire(preflight["normalized_call"]), preflight=preflight["preflight"])
        result = from_wire(broker("tool", payload))

        self.assertTrue(preflight["ok"])
        self.assertEqual(result.status, "completed")
        self.assertEqual(dict(executor.calls[0].arguments), {"tool": "payload"})

    def test_preflight_extension_exceptions_do_not_leak_details(self):
        def fail_normalizer(_arguments):
            raise RuntimeError("normalizer-private-detail")

        normalizer_spec = ToolSpec(
            "normalizer", input_contract=ToolInputContract(
                _CountArguments, fail_normalizer))
        normalizer_broker = self._parent_broker(normalizer_spec)
        normalizer_result = normalizer_broker(
            "tool_preflight",
            self._tool_payload(ToolCall("bad-normalizer", "normalizer", {"count": 3})))

        validator_spec = ToolSpec(
            "validator", input_contract=ToolInputContract(_FailingArguments))
        validator_broker = self._parent_broker(validator_spec)
        validator_result = validator_broker(
            "tool_preflight",
            self._tool_payload(ToolCall("bad-validator", "validator", {"count": 3})))

        self.assertFalse(normalizer_result["ok"])
        self.assertFalse(validator_result["ok"])
        self.assertNotIn("private-detail", normalizer_result["error"])
        self.assertNotIn("private-detail", validator_result["error"])
        self.assertEqual(normalizer_result["error"], "tool argument normalization failed")
        self.assertEqual(validator_result["error"],
                         "tool input validation failed")

    def test_policy_exception_is_safe_in_tool_result(self):
        class ExplodingPolicy:
            def authorize(self, _request):
                raise RuntimeError("policy-private-detail")

        spec = ToolSpec("policy_tool", required=("value",), read_only=True,
                        effect=ToolEffect.READ)
        broker = self._parent_broker(spec, policy=ExplodingPolicy())
        call = ToolCall("policy-failure", spec.name, {"value": "ok"})
        preflight = broker("tool_preflight", self._tool_payload(call))
        payload = self._tool_payload(
            from_wire(preflight["normalized_call"]), preflight=preflight["preflight"])

        result = from_wire(broker("tool", payload))

        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.error, "parent tool policy failed closed")
        self.assertNotIn("private-detail", result.error)

    def test_preflight_parse_and_rpc_failures_leave_contract_calls_unexecutable(self):
        spec = ToolSpec(
            "count_tool", input_contract=ToolInputContract(_CountArguments),
            read_only=True, effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _RecordingPolicy()
        broker = self._parent_broker(spec, executor, policy)
        malformed = self._tool_payload(ToolCall("placeholder", spec.name, {}))
        malformed["call"] = {
            "__type__": "ToolCall", "id": "parse-failure", "name": spec.name,
            "arguments": [],
        }

        parse_error = broker("tool_preflight", malformed)
        call = ToolCall("rpc-failure", spec.name, {"count": 3})
        payload = self._tool_payload(call)
        with mock.patch.object(
                broker, "_preflight_tool",
                side_effect=RuntimeError("simulated preflight RPC failure")):
            with self.assertRaisesRegex(RuntimeError, "preflight RPC failure"):
                broker("tool_preflight", payload)
        missing_preflight_result = from_wire(broker("tool", payload))

        self.assertFalse(parse_error["ok"])
        self.assertEqual(parse_error["call_id"], "parse-failure")
        self.assertEqual(missing_preflight_result.status, "rejected")
        self.assertEqual(policy.calls, [])
        self.assertEqual(executor.calls, [])

    def test_argument_parse_error_never_reaches_policy_or_executor(self):
        spec = ToolSpec("legacy_tool", required=("value",), read_only=True,
                        effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _RecordingPolicy()
        broker = self._parent_broker(spec, executor, policy)
        call = ToolCall(
            "argument-error", spec.name, {"value": "ok"},
            argument_error="arguments were not valid JSON")

        result = from_wire(broker("tool", self._tool_payload(call)))

        self.assertEqual(result.status, "rejected")
        self.assertEqual(policy.calls, [])
        self.assertEqual(executor.calls, [])

    def test_engineer_path_allowlist_blocks_preflight_and_execution(self):
        spec = ToolSpec("read_file", ("path",), read_only=True,
                        effect=ToolEffect.READ)
        executor = _CaptureExecutor()
        policy = _RecordingPolicy()
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / "allowed.txt").write_text("ok", encoding="utf-8")
            broker = ParentSubagentBroker(
                child_id="child", session_id="child", workspace=str(root),
                tool_specs={spec.name: spec}, executor=executor, policy=policy,
                cancel_event=threading.Event(), journal=lambda: None,
                path_allowlist=("allowed.txt",))

            allowed = ToolCall("allowed", "read_file", {"path": "allowed.txt"})
            preflight = broker("tool_preflight", self._tool_payload(
                allowed, workspace=str(root)))
            self.assertTrue(preflight["ok"])

            denied = ToolCall("denied", "read_file", {"path": "secret.txt"})
            denied_preflight = broker("tool_preflight", self._tool_payload(
                denied, workspace=str(root)))
            self.assertFalse(denied_preflight["ok"])
            self.assertIn("outside the engineer allowlist",
                          denied_preflight["error"])
            self.assertEqual(executor.calls, [])
            self.assertEqual(policy.calls, [])

    def test_cancel_after_side_effecting_handler_marks_result_unknown(self):
        cancel = threading.Event()
        spec = ToolSpec("write_file", ("path", "content"), effect=ToolEffect.WRITE)

        class Executor:
            def execute_with_cancel(self, call, cancel_event):
                cancel_event.set()
                return ToolResult(call.id, call.name, "wrote", "completed")

        broker = ParentSubagentBroker(
            child_id="child", session_id="child", workspace="work",
            tool_specs={spec.name: spec}, executor=Executor(),
            policy=AllowAllPolicy(), cancel_event=cancel,
            journal=lambda: None)
        call = ToolCall("write-1", "write_file", {"path": "x", "content": "y"})

        preflight = broker("tool_preflight", self._tool_payload(call))
        payload = self._tool_payload(
            from_wire(preflight["normalized_call"]), preflight=preflight["preflight"])
        result = from_wire(broker("tool", payload))

        self.assertEqual(result.status, "cancelled")
        self.assertTrue(result.side_effect_unknown)

    def test_cancel_before_tool_start_and_missing_cancel_contract_fail_closed(self):
        cancel = threading.Event()
        cancel.set()
        spec = ToolSpec("write_file", ("path", "content"), effect=ToolEffect.WRITE)

        class Executor:
            def execute(self, _call):
                raise AssertionError("side-effecting call must not start")

        broker = ParentSubagentBroker(
            child_id="child", session_id="child", workspace="work",
            tool_specs={spec.name: spec}, executor=Executor(),
            policy=AllowAllPolicy(), cancel_event=cancel,
            journal=lambda: None)
        call = ToolCall("write-2", "write_file", {"path": "x", "content": "y"})

        preflight = broker("tool_preflight", self._tool_payload(call))
        payload = self._tool_payload(
            from_wire(preflight["normalized_call"]), preflight=preflight["preflight"])
        result = from_wire(broker("tool", payload))

        self.assertEqual(result.status, "cancelled")
        self.assertFalse(result.side_effect_unknown)

    def test_parent_broker_observes_real_tool_result_without_changing_execution(self):
        spec = ToolSpec("read_file", ("path",), read_only=True,
                        effect=ToolEffect.READ)
        observed = []
        journal_calls = []

        def observe(call, result):
            observed.append((call, result))
            raise RuntimeError("observer failure must be isolated")

        broker = self._parent_broker(
            spec, on_tool_result=observe, journal=lambda: journal_calls)
        call = ToolCall("observed", spec.name, {"path": "input.txt"})
        preflight = broker("tool_preflight", self._tool_payload(call))
        result = from_wire(broker("tool", self._tool_payload(
            from_wire(preflight["normalized_call"]),
            preflight=preflight["preflight"])))

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.output, "captured")
        self.assertEqual(len(observed), 1)
        observed_call, observed_result = observed[0]
        self.assertIsInstance(observed_call, ToolCall)
        self.assertIsInstance(observed_result, ToolResult)
        self.assertEqual(observed_call.id, call.id)
        self.assertEqual(observed_result.output, "captured")
        self.assertEqual(journal_calls, [])

    def test_web_worker_applies_parent_model_tool_capabilities(self):
        capabilities = ModelCapabilities(
            supports_tools=False, source=CapabilitySource.CATALOG)
        spec = ToolSpec("read_file", ("path",), read_only=True)
        payload = {
            "session_id": "child", "parent_run_id": "parent-run",
            "workspace": "work", "system_prompt": "system", "task": "inspect",
            "tool_specs": tool_specs_to_wire({spec.name: spec}),
            "journal_enabled": False,
            "model_capabilities": to_wire(capabilities),
            "api_format": "openai", "base_url": "http://127.0.0.1:1/v1",
            "model": "capability-test", "max_attempts": 1,
            "max_output_tokens": 4096,
        }
        product = build_worker(
            payload, {"api_key": ""}, object(), threading.Event())
        adapter = product.runtime.model
        captured = {}

        def fake_response(request, *_args, **_kwargs):
            captured.update(request)
            return ModelResponse(text="ok")

        with mock.patch.object(adapter, "_blocking_response",
                                side_effect=fake_response):
            adapter.complete([{"role": "user", "content": "inspect"}])

        self.assertFalse(adapter.capabilities.supports_tools)
        self.assertEqual(adapter.tool_schemas[0]["function"]["name"], "read_file")
        self.assertNotIn("tools", captured)

    def test_engineer_worker_reads_envelope_from_launch_task_for_terminal_marker(self):
        with TemporaryDirectory() as tmp:
            spec = ToolSpec("read_file", ("path",), read_only=True)
            envelope = self._engineer_envelope()
            payload = {
                "session_id": "child", "parent_run_id": "parent-run",
                "workspace": tmp,
                "system_prompt": "trusted engineer prompt\n" + SUBAGENT_INSTRUCTION,
                "task": json.dumps({"engineer_envelope": envelope.to_dict()}),
                "tool_specs": tool_specs_to_wire({spec.name: spec}),
                "journal_enabled": False, "api_format": "openai",
                "base_url": "http://127.0.0.1:1/v1",
                "model": "gpt-6.3-astra", "max_attempts": 1,
                "max_output_tokens": 4096,
                "prompt_profile": envelope.prompt_profile.to_dict(),
                "engineer_prompt_template": "trusted engineer prompt",
                "engineer_terminal_marker": {
                    "store_path": str(Path(tmp) / "runtime.db"),
                    "session_id": "child", "batch_id": "batch-worker",
                    "child_id": "child-worker",
                },
            }
            product = build_engineer_worker(
                payload, {"api_key": ""}, object(), threading.Event())
            self.assertTrue(callable(product.runtime.run))

    def test_web_child_keeps_automatic_compaction(self):
        """The spawned child must compact on its own, like the parent run."""
        from oi_core.context import LlmAutoCompactor

        spec = ToolSpec("read_file", ("path",), read_only=True)
        payload = {
            "session_id": "child", "parent_run_id": "parent-run",
            "workspace": "work", "system_prompt": "system", "task": "inspect",
            "tool_specs": tool_specs_to_wire({spec.name: spec}),
            "journal_enabled": False,
            "api_format": "openai", "base_url": "http://127.0.0.1:1/v1",
            "model": "compact-test", "max_attempts": 1,
            "max_output_tokens": 4096,
            "context_window_tokens": 32000,
            "compact_budget_tokens": 16000,
            "auto_compact": True,
        }
        product = build_worker(
            payload, {"api_key": ""}, object(), threading.Event())

        self.assertIsInstance(product.runtime._auto_compact, LlmAutoCompactor)

    def test_web_child_without_auto_compact_keeps_the_default_compactor(self):
        """A payload that opts out must not build an LLM compactor."""
        from oi_core.context import LlmAutoCompactor

        spec = ToolSpec("read_file", ("path",), read_only=True)
        payload = {
            "session_id": "child", "parent_run_id": "parent-run",
            "workspace": "work", "system_prompt": "system", "task": "inspect",
            "tool_specs": tool_specs_to_wire({spec.name: spec}),
            "journal_enabled": False,
            "api_format": "openai", "base_url": "http://127.0.0.1:1/v1",
            "model": "compact-test", "max_attempts": 1,
            "max_output_tokens": 4096,
            "auto_compact": False,
        }
        product = build_worker(
            payload, {"api_key": ""}, object(), threading.Event())

        self.assertNotIsInstance(product.runtime._auto_compact, LlmAutoCompactor)

    def test_process_child_uses_parent_brokers_and_shared_journal(self):
        calls = []
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def _send(self, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith("/models"):
                    self._send({"data": []})
                    return
                self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                request = json.loads(self.rfile.read(length).decode("utf-8"))
                with lock:
                    calls.append(request)
                    call_number = len(calls)
                if call_number == 1:
                    message = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "read-input",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": "input.txt"}),
                            },
                        }],
                    }
                    finish_reason = "tool_calls"
                else:
                    tool_result = next(
                        (item.get("content", "") for item in reversed(request["messages"])
                         if item.get("role") == "tool"), "missing tool result")
                    message = {"role": "assistant",
                               "content": f"Child read: {tool_result}"}
                    finish_reason = "stop"
                self._send({
                    "choices": [{"index": 0, "message": message,
                                 "finish_reason": finish_reason}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 5},
                })

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "input.txt").write_text("parent workspace data", encoding="utf-8")
            adapter = OpenAIChatAdapter(
                base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                model="process-test", api_key="test-key", stream=False,
                max_attempts=1)
            executor = _RecordingExecutor(workspace)
            session = ChatSession(
                workspace, adapter=adapter, executor=executor,
                session_id="parent-web-session", approval=False)
            session.policy = _RecordingPolicy()
            parent_budget = RequestAttemptBudget(6, 20_000)
            session.active_run_id = "parent-web-run"
            bridge = session.subagent_bridge
            bridge.bind(parent_budget, session.active_run_id)
            rpc_calls = []
            original_broker_call = ParentSubagentBroker.__call__

            def record_broker_call(broker, operation, payload):
                result = original_broker_call(broker, operation, payload)
                rpc_calls.append((operation, dict(payload), result))
                return result

            try:
                with mock.patch.object(
                        ParentSubagentBroker, "__call__", record_broker_call):
                    receipt = bridge.dispatch(SubagentRequest(
                        task="Read input.txt and report its contents.",
                        label="process-child"))
                    bridge.finish_run()
                self.assertEqual(receipt.status, "completed")
                self.assertIn("parent workspace data", receipt.summary)
                self.assertEqual(receipt.usage["tool_uses"], 1)
                self.assertEqual(executor.calls, ["read_file"])
                self.assertEqual(executor.arguments, [{"path": "input.txt"}])
                self.assertGreaterEqual(len(session.policy.calls), 2)
                self.assertEqual(parent_budget.attempts_used, 2)
                self.assertEqual(parent_budget.tokens_used, 50)
                child_runs = session.store.list_runs(receipt.session_id)
                self.assertEqual(len(child_runs), 1)
                messages = session.store.load_messages(receipt.session_id)
                self.assertTrue(any(item.get("role") == "tool"
                                    for item in messages))
                with lock:
                    self.assertEqual(len(calls), 2)
                operations = [operation for operation, _payload, _result in rpc_calls]
                preflight_index = operations.index("tool_preflight")
                policy_index = operations.index("policy")
                tool_index = operations.index("tool")
                self.assertLess(preflight_index, policy_index)
                self.assertLess(policy_index, tool_index)
                preflight = rpc_calls[preflight_index][2]["preflight"]
                policy_payloads = [payload for operation, payload, _result in rpc_calls
                                   if operation == "policy"]
                tool_payload = rpc_calls[tool_index][1]
                self.assertTrue(policy_payloads)
                self.assertTrue(all(payload["preflight"] == preflight
                                    for payload in policy_payloads))
                self.assertEqual(tool_payload["preflight"], preflight)
                normalized_call = from_wire(
                    rpc_calls[preflight_index][2]["normalized_call"])
                self.assertEqual(dict(normalized_call.arguments),
                                 dict(from_wire(tool_payload["call"]).arguments))
            finally:
                bridge.finish_run()
                session.close()
                server.shutdown()
                server.server_close()
                server_thread.join(5)


if __name__ == "__main__":
    unittest.main()
