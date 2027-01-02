"""Production chat bridges expose run-scoped asynchronous child handles."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import (
    PromptProfile, ProtocolError, RunResult, RunStatus, ToolCall,
)
from oi_core.tasks.subagent import (
    ChildRuntime, ParentResources, SealedJournal, SubagentRequest,
)
from oi_core.tasks.process_worker import ProcessWorkerRuntime
from harness.tools.local_chat import Chat
from harness.tools.local_chat_subagent import SubagentBridge
from harness.tools.web_chat.server import ChatSession
from harness.tools.web_chat.subagents import (
    SUBAGENT_INSTRUCTION, WebSubagentBridge, _bound_engineer_envelope,
    _trusted_engineer_target_model,
)
from harness.tools.web_chat.prompt_profiles import (
    EmptyPromptTemplateError,
    PromptProfileModelMismatchError,
    PromptProfileResolverMissingError,
    PromptProfileTaskTypeError,
    PromptTemplateHashMismatchError,
    sha256_utf8,
)
from harness.tools.web_chat.tools import WebToolExecutor


def _result(status: RunStatus, text: str, run_id: str) -> RunResult:
    return RunResult(status, [{"role": "assistant", "content": text}],
                     1, (), (), run_id=run_id)


class _Hub:
    def __init__(self):
        self.events = []

    def publish(self, kind, **payload):
        self.events.append((kind, payload))


class TrustedEngineerTargetModelTests(unittest.TestCase):
    """The ContextHandoff model is usable only with a bound Goal proof."""

    @staticmethod
    def _session_and_metadata():
        bundle = SimpleNamespace(
            intent_slice=SimpleNamespace(
                parent_goal_id="goal-1", generation=3,
            ),
            envelope_hash="e" * 64,
            context_handoff=SimpleNamespace(target_model_id="gpt-6.3-astra"),
        )
        session = SimpleNamespace(goal_contract_bundle=bundle)
        metadata = {
            "goal_id": "goal-1", "generation": 3,
            "envelope_hash": "e" * 64,
        }
        return session, metadata

    def test_goal_engineer_identity_without_envelope_fails_closed(self):
        request = SubagentRequest(
            task="unscoped work", role="engineer",
            metadata={"goal_id": "goal-1", "envelope_hash": "hash-1"},
        )

        with self.assertRaisesRegex(ValueError, "requires an EngineerTaskEnvelope"):
            _bound_engineer_envelope(request)

    def test_legacy_engineer_without_goal_identity_remains_compatible(self):
        request = SubagentRequest(
            task="legacy work", role="engineer",
            metadata={"label": "legacy-extension"},
        )

        self.assertIsNone(_bound_engineer_envelope(request))

    def test_bound_handoff_model_is_selected(self):
        session, metadata = self._session_and_metadata()
        request = SubagentRequest(
            task="scoped work", role="engineer", metadata=metadata,
        )
        self.assertEqual(
            _trusted_engineer_target_model(session, request), "gpt-6.3-astra",
        )

    def test_unbound_role_goal_generation_or_hash_keeps_parent_model(self):
        session, metadata = self._session_and_metadata()
        cases = (
            SubagentRequest(task="scoped work", metadata=metadata),
            SubagentRequest(
                task="scoped work", role="engineer",
                metadata={**metadata, "goal_id": "other-goal"},
            ),
            SubagentRequest(
                task="scoped work", role="engineer",
                metadata={**metadata, "generation": 4},
            ),
            SubagentRequest(
                task="scoped work", role="engineer",
                metadata={**metadata, "envelope_hash": "f" * 64},
            ),
        )
        for request in cases:
            with self.subTest(request=request):
                self.assertIsNone(
                    _trusted_engineer_target_model(session, request),
                )

    def test_child_adapter_uses_only_the_trusted_model_override(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        parent = OpenAIChatAdapter(
            base_url="https://svip.example/v1", model="deepseek-advisor",
            api_key="test-only-placeholder", timeout=42,
            max_output_tokens=777, max_attempts=2, reasoning_effort="medium",
            stream=True,
        )
        session = SimpleNamespace(
            adapter=parent, _model_lock=threading.RLock(), capabilities=None,
        )
        child = ChatSession.new_child_adapter(
            session, target_model="gpt-6.3-astra",
        )
        self.assertIsInstance(child, OpenAIChatAdapter)
        self.assertEqual(child.model, "gpt-6.3-astra")
        self.assertEqual(child.base_url, parent.base_url)
        self.assertEqual(child.api_key, parent.api_key)
        self.assertEqual(child.timeout, parent.timeout)
        self.assertEqual(child.max_attempts, parent.max_attempts)
        self.assertEqual(child.output_token_limit, parent.output_token_limit)
        self.assertEqual(child.reasoning_effort, parent.reasoning_effort)
        self.assertFalse(child.stream)


class _NonCooperativeChild:
    """A child that ignores both cancellation and the forced abort."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def run(self):
        self.started.set()
        self.release.wait(30)
        return _result(RunStatus.COMPLETED, "late", "run-late")


class _BuildRecorder:
    """Child builder that hands out one non-cooperative child and keeps its budget."""

    def __init__(self) -> None:
        self.budgets = []
        self.child: _NonCooperativeChild | None = None

    def __call__(self, budget, child_id, _request):
        self.budgets.append(budget)
        self.child = _NonCooperativeChild()
        return ChildRuntime(self.child, f"session-{child_id}")


class _RecordingStore:
    """Minimal journal: records writes so sealing is observable."""

    def __init__(self) -> None:
        self.appended: list = []

    def append_event(self, event):
        self.appended.append(event)
        return event

    def append_events(self, events):
        self.appended.extend(events)
        return list(events)

    def save_checkpoint(self, *_args, **_kwargs):
        self.appended.append("checkpoint")
        return 1

    def message_max_ordinal(self) -> int:
        return 7


class AsyncCloseBoundaryTests(unittest.TestCase):
    """ASYNC-CLOSE-001: parent close must terminate without child cooperation."""

    #: The close ladder is 2s cooperative + 1s forced; this bound only has to be
    #: larger than the ladder and much smaller than "forever".
    CLOSE_BOUND = 8.0

    @staticmethod
    def _local_bridge(build):
        chat = SimpleNamespace(active_budget=RequestAttemptBudget(None, None),
                               session_id="local-session", lock=threading.Lock(),
                               _lock=threading.Lock(),
                               _cancel_event=threading.Event())
        bridge = SubagentBridge(chat)
        bridge._build_child = build
        return bridge

    @staticmethod
    def _web_bridge(build):
        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                  lock=threading.Lock(),
                                  cancel_event=threading.Event(),
                                  child_system_prompt=lambda instruction: instruction)
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)
        # The dispatcher captures the builder at bind() time.
        bridge._build_child = build
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        return bridge

    def _assert_bounded_close(self, bridge, build):
        future = bridge.start(SubagentRequest(task="work", label="hang"))
        child = build.child
        self.assertTrue(child.started.wait(5))
        began = time.monotonic()
        closer = threading.Thread(target=bridge.finish_run, daemon=True)
        closer.start()
        try:
            closer.join(self.CLOSE_BOUND)
            self.assertFalse(closer.is_alive(),
                             "finish_run must not block on a non-cooperative child")
        finally:
            child.release.set()
        self.assertLess(time.monotonic() - began, self.CLOSE_BOUND)
        self.assertTrue(future.abandoned)
        self.assertTrue(future.forced)
        # The abandoned child must not be able to spend the parent ledger.
        self.assertFalse(build.budgets[0].reserve_attempt())
        self.assertTrue(build.budgets[0].revoked_reason)

    def test_local_finish_run_bounds_a_non_cooperative_child(self):
        build = _BuildRecorder()
        self._assert_bounded_close(self._local_bridge(build), build)

    def test_web_finish_run_bounds_a_non_cooperative_child(self):
        build = _BuildRecorder()
        self._assert_bounded_close(self._web_bridge(build), build)

    def test_local_abandoned_child_is_recorded_killed_not_completed(self):
        build = _BuildRecorder()
        bridge = self._local_bridge(build)
        future = bridge.start(SubagentRequest(task="work", label="hang"))
        self.assertTrue(build.child.started.wait(5))
        bridge.finish_run()
        # The abandoned thread still finishes its own run; its late result must
        # not overwrite the terminal outcome the parent already wrote.
        build.child.release.set()
        self.assertTrue(future._done.wait(5))
        self.assertEqual(future.result(timeout=0).status, "killed")
        records = [record for record in bridge._dispatcher._kernel.records
                   if record.child_id == future.child_id]
        self.assertEqual([record.kind for record in records], ["killed"])

    def test_abandoned_child_cannot_write_the_parent_journal(self):
        store = _RecordingStore()
        sealed = SealedJournal(store)

        sealed.append_event("before")
        self.assertEqual(store.appended, ["before"])
        self.assertTrue(sealed.seal())
        self.assertFalse(sealed.seal(), "sealing twice must not report a change")

        sealed.append_event("after")
        self.assertEqual(sealed.append_events(["batch"]), [])
        self.assertEqual(sealed.save_checkpoint("s", "r", {}), 0)
        self.assertEqual(store.appended, ["before"])
        # Sealing stops writes; it must not blind the child's own reads.
        self.assertEqual(sealed.message_max_ordinal(), 7)

    def test_journal_seal_waits_for_an_in_flight_write(self):
        class BlockingStore(_RecordingStore):
            def __init__(self):
                super().__init__()
                self.write_entered = threading.Event()
                self.release_write = threading.Event()

            def append_event(self, event):
                self.write_entered.set()
                self.release_write.wait(5)
                return super().append_event(event)

        store = BlockingStore()
        sealed = SealedJournal(store)
        writer = threading.Thread(target=sealed.append_event, args=("in-flight",))
        writer.start()
        self.assertTrue(store.write_entered.wait(2))

        seal_started = threading.Event()
        seal_finished = threading.Event()

        def seal_journal():
            seal_started.set()
            sealed.seal()
            seal_finished.set()

        sealer = threading.Thread(target=seal_journal)
        sealer.start()
        try:
            self.assertTrue(seal_started.wait(2))
            self.assertFalse(seal_finished.wait(0.05))
        finally:
            store.release_write.set()
        writer.join(2)
        sealer.join(2)

        self.assertFalse(writer.is_alive())
        self.assertFalse(sealer.is_alive())
        self.assertTrue(seal_finished.is_set())
        sealed.append_event("after-seal")
        self.assertEqual(store.appended, ["in-flight"])

    def test_parent_resource_close_bounds_a_blocked_journal_write(self):
        class BlockingStore(_RecordingStore):
            def __init__(self):
                super().__init__()
                self.write_entered = threading.Event()
                self.release_write = threading.Event()

            def append_event(self, event):
                self.write_entered.set()
                self.release_write.wait(5)
                return super().append_event(event)

        store = BlockingStore()
        resources = ParentResources(RequestAttemptBudget(None, None))
        sealed = resources.seal_journal(store)
        writer = threading.Thread(target=sealed.append_event,
                                  args=("in-flight",))
        writer.start()
        self.assertTrue(store.write_entered.wait(2))
        started = time.monotonic()

        try:
            resources.revoke("test_close")
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertTrue(resources.side_effect_unknown)
            self.assertTrue(sealed.sealed)
            sealed.append_event("after-seal")
            self.assertEqual(store.appended, [])
        finally:
            store.release_write.set()
            writer.join(2)

        self.assertFalse(writer.is_alive())
        self.assertEqual(store.appended, ["in-flight"])
        self.assertTrue(resources.side_effect_unknown)

    def test_abandoned_child_with_unknown_effect_needs_reconciliation(self):
        build = _BuildRecorder()
        bridge = self._local_bridge(build)
        future = bridge.start(SubagentRequest(task="work", label="unknown"))
        child = build.child
        self.assertTrue(child.started.wait(5))
        child.side_effect_unknown = True

        bridge.finish_run()

        record = next(item for item in bridge._dispatcher._kernel.records
                      if item.child_id == future.child_id)
        self.assertEqual(record.status, "needs_reconciliation")
        self.assertIn("outcome is unknown", record.detail)
        self.assertFalse(child.release.is_set())
        child.release.set()
        self.assertTrue(future._done.wait(5))

    def test_web_abandoned_child_reports_the_ledger_outcome_not_killed(self):
        """The Web record must not hide an unknown side effect behind 'killed'."""
        build = _BuildRecorder()
        bridge = self._web_bridge(build)
        future = bridge.start(SubagentRequest(task="work", label="unknown"))
        child = build.child
        self.assertTrue(child.started.wait(5))
        child.side_effect_unknown = True

        bridge.finish_run()

        record = next(item for item in bridge._dispatcher._kernel.records
                      if item.child_id == future.child_id)
        self.assertEqual(record.status, "needs_reconciliation")
        snapshot = next(item for item in bridge.snapshot()
                        if item["child_id"] == future.child_id)
        self.assertEqual(snapshot["status"], "needs_reconciliation")
        receipts = [payload for kind, payload in bridge.session.hub.events
                    if kind == "subagent_receipt"
                    and payload.get("child_id") == future.child_id]
        self.assertTrue(receipts)
        self.assertEqual(receipts[-1]["status"], "needs_reconciliation")
        child.release.set()
        self.assertTrue(future._done.wait(5))

    def test_web_abandoned_child_without_a_ledger_record_stays_killed(self):
        """A child the ledger never saw keeps the plain 'killed' outcome."""
        bridge = self._web_bridge(_BuildRecorder())
        bridge.records["orphan-child"] = {"child_id": "orphan-child"}

        bridge._record_abandoned("orphan-child")

        snapshot = bridge.snapshot()[0]
        self.assertEqual(snapshot["status"], "killed")
        self.assertEqual(snapshot["error"], "abandoned at parent close")

    def test_child_that_finishes_first_keeps_its_own_outcome(self):
        """A close race must not rewrite a child that already reported success.

        Both bridges share this logic and only one of them got it right the
        first time, so both are checked.
        """
        for make in (self._local_bridge, self._web_bridge):
            with self.subTest(bridge=make.__name__,
                              child_id=f"fast-{make.__name__}"):
                build = _BuildRecorder()
                bridge = make(build)
                future = bridge.start(
                    SubagentRequest(task="work", label=f"fast-{make.__name__}"))
                self.assertTrue(build.child.started.wait(5))
                # Let the child finish on its own *before* the run closes.
                build.child.release.set()
                self.assertTrue(future._done.wait(5))
                bridge.finish_run()
                receipt = future.result(timeout=0)
                self.assertEqual(receipt.status, RunStatus.COMPLETED.value)
                self.assertFalse(future.abandoned_by_parent)
                records = [record for record in bridge._dispatcher._kernel.records
                           if record.child_id == future.child_id]
                self.assertEqual([record.kind for record in records],
                                 ["completed"])
                if make is self._web_bridge:
                    self.assertEqual(bridge.snapshot()[0]["status"],
                                     RunStatus.COMPLETED.value)


class AsyncSubagentBridgeTests(unittest.TestCase):
    def test_local_bridge_starts_polls_and_cleans_up_run_scoped_handle(self):
        started = threading.Event()
        release = threading.Event()
        chat = SimpleNamespace(active_budget=RequestAttemptBudget(None, None),
                               session_id="local-session", lock=threading.Lock(),
                               _lock=threading.Lock(),
                               _cancel_event=threading.Event())
        bridge = SubagentBridge(chat)

        class Child:
            def run(self):
                started.set()
                release.wait(2)
                return _result(RunStatus.COMPLETED, "local child done", "run-local")

        bridge._build_child = lambda _budget, child_id, _request: ChildRuntime(
            Child(), f"session-{child_id}")
        future = bridge.start(SubagentRequest(task="work", label="local-child"))

        self.assertTrue(started.wait(2))
        self.assertEqual(bridge.poll(future.child_id), ("running", None, ""))
        release.set()
        self.assertEqual(future.result(timeout=2).summary, "local child done")
        status, receipt, error = bridge.poll(future.child_id)
        self.assertEqual(status, RunStatus.COMPLETED.value)
        self.assertEqual(receipt.summary, "local child done")
        self.assertEqual(error, "")

        bridge.finish_run()
        self.assertEqual(bridge.poll(future.child_id), ("unknown", None, ""))

    def test_local_parent_finish_cancels_and_joins_pending_children(self):
        started = threading.Event()
        chat = SimpleNamespace(active_budget=RequestAttemptBudget(None, None),
                               session_id="local-session", lock=threading.Lock(),
                               _lock=threading.Lock(),
                               _cancel_event=threading.Event())
        bridge = SubagentBridge(chat)

        def build_child(_budget, child_id, request):
            class Child:
                def run(self):
                    started.set()
                    request.cancel_event.wait(2)
                    status = (RunStatus.CANCELLED if request.cancel_event.is_set()
                              else RunStatus.COMPLETED)
                    return _result(status, "stopped", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        bridge._build_child = build_child
        future = bridge.start(SubagentRequest(task="work", label="pending-child"))
        self.assertTrue(started.wait(2))

        bridge.finish_run()

        self.assertTrue(future.done())
        self.assertEqual(future.result(timeout=0).status,
                         RunStatus.CANCELLED.value)
        self.assertEqual(bridge.cancel_all(), 0)

    def test_web_bridge_publishes_async_receipt_and_cleans_run_handles(self):
        started = threading.Event()
        release = threading.Event()
        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                 lock=threading.Lock(),
                                 cancel_event=threading.Event())
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        class Child:
            def run(self):
                started.set()
                release.wait(2)
                return _result(RunStatus.COMPLETED, "web child done", "run-web")

        bridge._build_child = lambda _budget, child_id, _request: ChildRuntime(
            Child(), f"session-{child_id}")
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        future = bridge.start(SubagentRequest(task="work", label="web-child"))

        self.assertTrue(started.wait(2))
        self.assertEqual(bridge.result(future.child_id), ("running", None, ""))
        release.set()
        self.assertEqual(future.result(timeout=2).summary, "web child done")
        status, receipt, error = bridge.result(future.child_id)
        self.assertEqual(status, RunStatus.COMPLETED.value)
        self.assertEqual(receipt.summary, "web child done")
        self.assertEqual(error, "")
        self.assertEqual(bridge.snapshot()[0]["status"], "completed")
        self.assertTrue(any(kind == "subagent_receipt"
                            for kind, _payload in session.hub.events))

        bridge.finish_run()
        self.assertEqual(bridge.result(future.child_id), ("unknown", None, ""))

    def test_web_bridge_preserves_legacy_engineer_metadata(self):
        captured = {}
        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event())
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        class Child:
            @staticmethod
            def run():
                return _result(RunStatus.COMPLETED, "done", "run-envelope")

        def build_child(_budget, child_id, request):
            captured["child_id"] = child_id
            captured["request"] = request
            return ChildRuntime(Child(), f"session-{child_id}")

        bridge._build_child = build_child
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        request = SubagentRequest(
            task="scoped work", label="engineer", role="engineer",
            metadata={
                "tool_allowlist": ["read_file"],
                "path_allowlist": ["src/a.py"],
            })

        future = bridge.start(request)
        receipt = future.result(timeout=2)
        self.assertEqual(receipt.status, RunStatus.COMPLETED.value)
        self.assertNotEqual(captured["child_id"], "engineer")
        effective = captured["request"]
        self.assertEqual(effective.role, "engineer")
        self.assertEqual(dict(effective.metadata), dict(request.metadata))
        bridge.finish_run()

    def test_web_launch_payload_keeps_automatic_compaction(self):
        """The spawned Web child must keep the parent's auto-compaction."""
        from harness.tools.web_chat.model import OpenAIChatAdapter

        captured = {}
        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(),
            cancel_event=threading.Event(),
            child_system_prompt=lambda instruction: instruction,
            new_child_adapter=lambda: OpenAIChatAdapter(
                base_url="http://127.0.0.1:1/v1", model="compact-test",
                api_key="", stream=False),
            active_run_id="parent-run",
            workspace="work",
            subagent_max_turns=8,
            context_window=32000,
            compact_budget=16000,
            reasoning_effort="",
            capabilities=None,
            policy=SimpleNamespace(version="1"),
        )
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")

        original = ProcessWorkerRuntime.__init__

        def capture(self, spec, **kwargs):
            captured.update(spec.payload)
            original(self, spec, **kwargs)

        with mock.patch.object(ProcessWorkerRuntime, "__init__", capture):
            bridge.start(SubagentRequest(task="work", label="compact-child"))

        self.assertTrue(captured.get("auto_compact"))
        self.assertEqual(captured.get("context_window_tokens"), 32000)
        self.assertEqual(captured.get("compact_budget_tokens"), 16000)

    def test_web_goal_engineer_missing_envelope_fails_closed(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        captured = []
        child_system_prompt = mock.Mock(
            side_effect=lambda instruction: f"GLOBAL_SECRET::{instruction}")
        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event(),
            child_system_prompt=child_system_prompt,
            new_child_adapter=lambda: OpenAIChatAdapter(
                base_url="http://127.0.0.1:1/v1", model="prompt-test",
                api_key="", stream=False),
            active_run_id="parent-run", workspace="work",
            subagent_max_turns=8, context_window=32000,
            compact_budget=16000, reasoning_effort="", capabilities=None,
            policy=SimpleNamespace(version="1"),
        )
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        def capture(self, spec, **kwargs):
            captured.append(dict(spec.payload))

        trusted = SubagentRequest(
            task="trusted work", role="engineer",
            metadata={"envelope_hash": "trusted-envelope"})
        ordinary = SubagentRequest(task="ordinary work")
        with self.assertRaisesRegex(ValueError, "requires an EngineerTaskEnvelope"):
            bridge._build_child(
                RequestAttemptBudget(None, None), "trusted-child", trusted)
        with mock.patch.object(ProcessWorkerRuntime, "__init__", capture):
            bridge._build_child(
                RequestAttemptBudget(None, None), "ordinary-child", ordinary)

        ordinary_prompt = captured[0]["system_prompt"]
        self.assertIn(SUBAGENT_INSTRUCTION, ordinary_prompt)
        self.assertIn("GLOBAL_SECRET", ordinary_prompt)
        child_system_prompt.assert_called_once_with(SUBAGENT_INSTRUCTION)

    def test_web_engineer_prompt_profile_missing_envelope_fails_closed(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        template = "ENGINEER_TEMPLATE\nOnly execute the authorized slice."
        profile = PromptProfile(
            prompt_id="test.engineer",
            prompt_version="1",
            model_id="prompt-test",
            task_types=("goal_engineer",),
            template_sha256=sha256_utf8(template),
        )

        class Resolver:
            def __init__(self):
                self.profile = None

            def resolve(self, value):
                self.profile = value
                return template

        resolver = Resolver()
        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event(),
            child_system_prompt=lambda instruction: f"GLOBAL_SECRET::{instruction}",
            prompt_profile_resolver=resolver,
            new_child_adapter=lambda: OpenAIChatAdapter(
                base_url="http://127.0.0.1:1/v1", model="prompt-test",
                api_key="", stream=False),
            active_run_id="parent-run", workspace="work",
            subagent_max_turns=8, context_window=32000,
            compact_budget=16000, reasoning_effort="", capabilities=None,
            policy=SimpleNamespace(version="1"),
        )
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)
        captured = {}

        def capture(self, spec, **kwargs):
            captured.update(spec.payload)

        request = SubagentRequest(
            task="trusted work", role="engineer",
            metadata={"envelope_hash": "bound-envelope",
                      "prompt_profile": profile.to_dict()},
        )
        with self.assertRaisesRegex(ValueError, "requires an EngineerTaskEnvelope"):
            bridge._build_child(
                RequestAttemptBudget(None, None), "profile-child", request)
        self.assertEqual(captured, {})
        self.assertIsNone(resolver.profile)

    def test_web_engineer_prompt_profile_validation_precedes_worker_creation(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter

        template = "ENGINEER_TEMPLATE\nOnly execute the authorized slice."
        profile = PromptProfile(
            prompt_id="test.engineer",
            prompt_version="1",
            model_id="prompt-test",
            task_types=("goal_engineer",),
            template_sha256=sha256_utf8(template),
        )
        blank_template = " \n\t"
        blank_profile = PromptProfile(
            prompt_id="test.engineer",
            prompt_version="1",
            model_id="prompt-test",
            task_types=("goal_engineer",),
            template_sha256=sha256_utf8(blank_template),
        )
        non_engineer_profile = PromptProfile(
            prompt_id="test.engineer",
            prompt_version="1",
            model_id="prompt-test",
            task_types=("other_task",),
            template_sha256=sha256_utf8(template),
        )

        def make_session(model, resolver_marker):
            values = {
                "session_id": "web-session", "hub": _Hub(), "store": None,
                "lock": threading.Lock(),
                "cancel_event": threading.Event(),
                "child_system_prompt": lambda instruction: instruction,
                "new_child_adapter": lambda: OpenAIChatAdapter(
                    base_url="http://127.0.0.1:1/v1", model=model,
                    api_key="", stream=False),
                "active_run_id": "parent-run", "workspace": "work",
                "subagent_max_turns": 8, "context_window": 32000,
                "compact_budget": 16000, "reasoning_effort": "",
                "capabilities": None, "policy": SimpleNamespace(version="1"),
            }
            if resolver_marker is not None:
                values["prompt_profile_resolver"] = resolver_marker
            return SimpleNamespace(**values)

        cases = (
            ("missing resolver", "prompt-test", None,
             profile.to_dict(), PromptProfileResolverMissingError),
            ("hash mismatch", "prompt-test", lambda value: template + "tampered",
             profile.to_dict(), PromptTemplateHashMismatchError),
            ("model mismatch", "other-model", lambda value: template,
             profile.to_dict(), PromptProfileModelMismatchError),
            ("malformed mapping", "prompt-test", lambda value: template,
             {"prompt_id": "test.engineer"}, ProtocolError),
            ("empty template", "prompt-test", lambda value: blank_template,
             blank_profile.to_dict(), EmptyPromptTemplateError),
            ("missing goal_engineer", "prompt-test", lambda value: template,
             non_engineer_profile.to_dict(), PromptProfileTaskTypeError),
        )
        for label, model, resolver, raw_profile, error_type in cases:
            with self.subTest(label=label):
                bridge = WebSubagentBridge(
                    make_session(model, resolver), tool_specs={}, executor=None,
                    max_children=1)
                request = SubagentRequest(
                    task="trusted work", role="engineer",
                    metadata={"prompt_profile": raw_profile},
                )
                with mock.patch.object(
                        ProcessWorkerRuntime, "__init__",
                        side_effect=AssertionError("worker must not be created")) as init:
                    with self.assertRaises(error_type):
                        bridge._build_child(
                            RequestAttemptBudget(None, None),
                            f"profile-child-{label}", request)
                init.assert_not_called()

    def test_web_engineer_allowlist_filters_worker_tool_specs(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter
        from oi_core.tools import ToolSpec

        captured = {}
        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event(),
            child_system_prompt=lambda instruction: instruction,
            new_child_adapter=lambda: OpenAIChatAdapter(
                base_url="http://127.0.0.1:1/v1", model="filter-test",
                api_key="", stream=False),
            active_run_id="parent-run", workspace="work",
            subagent_max_turns=8, context_window=32000,
            compact_budget=16000, reasoning_effort="", capabilities=None,
            policy=SimpleNamespace(version="1"),
        )
        specs = {
            "read_file": ToolSpec("read_file"),
            "write_file": ToolSpec("write_file"),
            "bash": ToolSpec("bash"),
            "subagent": ToolSpec("subagent"),
        }
        bridge = WebSubagentBridge(session, tool_specs=specs, executor=None,
                                   max_children=1)
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        original = ProcessWorkerRuntime.__init__

        def capture(self, spec, **kwargs):
            captured.update(spec.payload)
            original(self, spec, **kwargs)

        request = SubagentRequest(
            task="scoped work", label="engineer", role="engineer",
            metadata={
                "tool_allowlist": ["read_file", "bash"],
                "path_allowlist": ["allowed.txt"],
            })
        with mock.patch.object(ProcessWorkerRuntime, "__init__", capture):
            bridge.start(request)

        names = {item["name"] for item in captured["tool_specs"]}
        self.assertEqual(names, {"read_file"})
        bridge.finish_run()

    def test_web_engineer_tool_projection_event_is_safe_and_path_scoped(self):
        from harness.tools.web_chat.model import OpenAIChatAdapter
        from oi_core.tools import ToolSpec

        hub = _Hub()
        session = SimpleNamespace(
            session_id="web-session", hub=hub, store=None,
            lock=threading.Lock(), cancel_event=threading.Event(),
            child_system_prompt=lambda instruction: instruction,
            new_child_adapter=lambda: OpenAIChatAdapter(
                base_url="http://127.0.0.1:1/v1", model="filter-test",
                api_key="", stream=False),
            active_run_id="parent-run", workspace="work",
            subagent_max_turns=8, context_window=32000,
            compact_budget=16000, reasoning_effort="", capabilities=None,
            policy=SimpleNamespace(version="1"),
        )
        specs = {
            "read_file": ToolSpec("read_file"),
            "bash": ToolSpec("bash"),
            "job": ToolSpec("job"),
        }
        bridge = WebSubagentBridge(session, tool_specs=specs, executor=None,
                                   max_children=1)
        captured = []
        original = ProcessWorkerRuntime.__init__

        def capture(self, spec, **kwargs):
            captured.append(dict(spec.payload))
            original(self, spec, **kwargs)

        scoped_request = SubagentRequest(
            task="scoped work", role="engineer",
            cancel_event=threading.Event(),
            metadata={
                "tool_allowlist": ["read_file", "bash", "job"],
                "path_allowlist": ["allowed.txt"],
            })
        unscoped_request = SubagentRequest(
            task="unscoped work", role="engineer",
            cancel_event=threading.Event(),
            metadata={"tool_allowlist": ["read_file", "bash", "job"]})

        with mock.patch.object(ProcessWorkerRuntime, "__init__", capture):
            bridge._build_child(
                RequestAttemptBudget(None, None), "scoped-child",
                scoped_request)
            bridge._build_child(
                RequestAttemptBudget(None, None), "unscoped-child",
                unscoped_request)

        scoped_names = {
            item["name"] for item in captured[0]["tool_specs"]
        }
        self.assertEqual(scoped_names, {"read_file"})
        projection_events = [
            payload for kind, payload in hub.events
            if kind == "engineer_tool_projection"
        ]
        self.assertEqual(projection_events, [{
            "child_id": "scoped-child",
            "requested_tools": ["bash", "job", "read_file"],
            "effective_tools": ["read_file"],
            "removed_tools": ["bash", "job"],
            "run_id": "parent-run",
            "reason": "path_allowlist_shell_restriction",
        }])
        scoped_projection = next(
            event for event in projection_events
            if event["child_id"] == "scoped-child"
        )
        self.assertEqual(scoped_projection["run_id"], "parent-run")

    def test_web_engineer_path_scope_removes_shell_tools_without_tool_allowlist(self):
        from harness.tools.web_chat.subagents import _apply_engineer_tool_allowlist
        from oi_core.tools import ToolSpec

        specs = {
            name: ToolSpec(name)
            for name in ("read_file", "write_file", "bash", "job")
        }
        request = SubagentRequest(
            task="scoped work", role="engineer",
            metadata={"path_allowlist": ["allowed.txt"]})

        filtered = _apply_engineer_tool_allowlist(specs, request)

        self.assertEqual(set(filtered), {"read_file", "write_file"})

    def test_web_parent_finish_cancels_and_joins_pending_children(self):
        started = threading.Event()
        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                 lock=threading.Lock(),
                                 cancel_event=threading.Event())
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        def build_child(_budget, child_id, request):
            class Child:
                def run(self):
                    started.set()
                    request.cancel_event.wait(2)
                    status = (RunStatus.CANCELLED if request.cancel_event.is_set()
                              else RunStatus.COMPLETED)
                    return _result(status, "stopped", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        bridge._build_child = build_child
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        future = bridge.start(SubagentRequest(task="work", label="pending-child"))
        self.assertTrue(started.wait(2))

        bridge.finish_run()

        self.assertTrue(future.done())
        self.assertEqual(future.result(timeout=0).status,
                         RunStatus.CANCELLED.value)
        self.assertEqual(bridge.snapshot()[0]["status"], "cancelled")

    def test_cancelled_parent_cannot_admit_a_late_child(self):
        chat = SimpleNamespace(
            active_budget=RequestAttemptBudget(None, None),
            session_id="local-session", _lock=threading.Lock(),
            _cancel_event=threading.Event())
        chat._cancel_event.set()
        local = SubagentBridge(chat)
        with self.assertRaisesRegex(RuntimeError, "parent run is cancelling"):
            local.start(SubagentRequest(task="work"))
        self.assertEqual(local._futures, {})

        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event())
        session.cancel_event.set()
        web = WebSubagentBridge(session, tool_specs={}, executor=None)
        web.bind(RequestAttemptBudget(None, None), "parent-run")
        with self.assertRaisesRegex(RuntimeError, "parent run is cancelling"):
            web.start(SubagentRequest(task="work"))
        self.assertEqual(web._futures, {})

    def test_cancelling_child_does_not_interrupt_a_shared_parent_adapter(self):
        started = threading.Event()

        class Adapter:
            def __init__(self):
                self.interrupts = 0

            def interrupt(self):
                self.interrupts += 1

        parent_adapter = Adapter()
        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event(),
            adapter=parent_adapter)
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        def build_child(_budget, child_id, request):
            class Child:
                def run(self):
                    started.set()
                    request.cancel_event.wait(2)
                    return _result(RunStatus.CANCELLED, "stopped", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        bridge._build_child = build_child
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        future = bridge.start(SubagentRequest(task="work", label="child"))
        self.assertTrue(started.wait(2))
        with bridge._lock:
            bridge._child_adapters[future.child_id] = parent_adapter

        self.assertTrue(bridge.cancel(future.child_id))
        self.assertEqual(parent_adapter.interrupts, 0)
        self.assertEqual(future.result(timeout=2).status,
                         RunStatus.CANCELLED.value)
        bridge.finish_run()

    def test_local_chat_routes_async_tool_calls_to_the_bridge(self):
        class FakeBridge:
            def start(self, request):
                self.request = request
                return SimpleNamespace(child_id="local-id")

            @staticmethod
            def poll(child_id):
                return "running", None, ""

            @staticmethod
            def cancel(child_id):
                return child_id == "local-id"

        chat = Chat.__new__(Chat)
        chat.tool_specs = {name: object() for name in (
            "subagent_start", "subagent_result", "subagent_cancel")}
        chat.subagents = FakeBridge()

        started = json.loads(chat._execute_tool({
            "tool": "subagent_start", "task": "inspect one path"}))
        status = json.loads(chat._execute_tool({
            "tool": "subagent_result", "child_id": "local-id"}))
        cancelled = json.loads(chat._execute_tool({
            "tool": "subagent_cancel", "child_id": "local-id"}))

        self.assertEqual(started, {"child_id": "local-id", "status": "running"})
        self.assertEqual(chat.subagents.request.task, "inspect one path")
        self.assertEqual(status["status"], "running")
        self.assertEqual(cancelled["status"], "cancelling")

    def test_web_tool_executor_routes_async_tool_calls_to_the_bridge(self):
        class FakeBridge:
            def start(self, request):
                self.request = request
                return SimpleNamespace(child_id="web-id")

            @staticmethod
            def result(child_id):
                return "running", None, ""

            @staticmethod
            def cancel(child_id):
                return child_id == "web-id"

        with TemporaryDirectory() as workspace:
            executor = WebToolExecutor(Path(workspace))
            executor.subagent_bridge = FakeBridge()
            started = executor.execute(ToolCall(
                "start", "subagent_start", {"task": "inspect one path"}))
            status = executor.execute(ToolCall(
                "poll", "subagent_result", {"child_id": "web-id"}))
            cancelled = executor.execute(ToolCall(
                "cancel", "subagent_cancel", {"child_id": "web-id"}))

        self.assertEqual(json.loads(started.output),
                         {"child_id": "web-id", "status": "running"})
        self.assertEqual(executor.subagent_bridge.request.task, "inspect one path")
        self.assertEqual(json.loads(status.output)["status"], "running")
        self.assertEqual(json.loads(cancelled.output)["status"], "cancelling")

    def test_async_labels_are_unique_and_sync_labels_remain_compatible(self):
        def build_child(_budget, child_id, _request):
            class Child:
                @staticmethod
                def run():
                    return _result(RunStatus.COMPLETED, "done", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        local_chat = SimpleNamespace(
            active_budget=RequestAttemptBudget(None, None),
            session_id="local-session", lock=threading.Lock(),
            _lock=threading.Lock(), _cancel_event=threading.Event())
        local = SubagentBridge(local_chat)
        local._build_child = build_child
        local_futures = [local.start(SubagentRequest(task="work", label="same"))
                         for _ in range(2)]
        self.assertNotEqual(local_futures[0].child_id, local_futures[1].child_id)
        local.finish_run()
        self.assertEqual(local.dispatch(
            SubagentRequest(task="sync", label="same")).child_id, "same")
        local.finish_run()

        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                 lock=threading.Lock(),
                                 cancel_event=threading.Event())
        web = WebSubagentBridge(session, tool_specs={}, executor=None)
        web._build_child = build_child
        web.bind(RequestAttemptBudget(None, None), "parent-run")
        web_futures = [web.start(SubagentRequest(task="work", label="same"))
                       for _ in range(2)]
        self.assertNotEqual(web_futures[0].child_id, web_futures[1].child_id)
        web.finish_run()
        self.assertEqual(web.dispatch(
            SubagentRequest(task="sync", label="same")).child_id, "same")
        web.finish_run()


if __name__ == "__main__":
    unittest.main()
