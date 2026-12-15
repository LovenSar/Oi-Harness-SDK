"""Invariants for Slice 5A loop performance & hot-path optimizations."""
from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from agent_runtime.domains.ctf_tools import shell as ctf_shell
from oi_core.budget import payload_utf8_bytes as budget_payload_utf8_bytes
from oi_core.context._core import (
    _ESTIMATION_CACHE_SIZE,
    _cached_flat_message_utf8_bytes,
    _cached_text_utf8_bytes,
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    message_utf8_bytes,
    messages_utf8_bytes,
    micro_compact_messages,
    payload_utf8_bytes,
    text_utf8_bytes,
)
from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolHookDecision
from oi_core.engine.adapters import RuntimeHooks
from oi_core.engine.runtime import AgentRuntime
from oi_core.engine.tools import ToolExecutionMixin, _ScopedCancel
from oi_core.policy import (
    AllowAllPolicy,
    CapabilityPolicy,
    DenyRule,
    PolicyAction,
)
from oi_core.tools._core import TOOL_SPECS, ToolEffect, ToolSpec


def _uncached_payload_bytes(messages: list[dict[str, Any]]) -> int:
    encoded = json.dumps(
        messages, ensure_ascii=False, separators=(",", ":"), default=str
    ).encode("utf-8")
    return len(encoded) + 16


# ── 1. Token / UTF-8 Estimation Equivalence & Mutation Safety ────────────────


def test_utf8_estimation_matches_ground_truth_across_shapes():
    cases: list[list[dict[str, Any]]] = [
        [],
        [{"role": "user", "content": ""}],
        [{"role": "user", "content": "hello world"}],
        [{"role": "user", "content": "你好世界 🚀 中文测试 UTF-8 多字节"}],
        [
            {"role": "system", "content": "rules"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": '{"command":"echo 中文"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "name": "bash",
                "content": "输出: ok\n",
            },
        ],
        [
            {"role": "user", "content": [{"type": "text", "text": "block 1"}, {"type": "text", "text": "块 2"}]},
        ],
    ]
    for messages in cases:
        expected = _uncached_payload_bytes(messages)
        assert payload_utf8_bytes(messages) == expected
        assert payload_utf8_bytes(messages) == budget_payload_utf8_bytes(messages)
        assert messages_utf8_bytes(messages) + 16 == expected


def test_flat_cache_disambiguates_bool_int_float_and_in_place_mutations():
    _cached_flat_message_utf8_bytes.cache_clear()

    m_int = {"role": "user", "flag": 1, "content": "x"}
    m_bool = {"role": "user", "flag": True, "content": "x"}
    m_float = {"role": "user", "flag": 1.0, "content": "x"}
    assert message_utf8_bytes(m_int) == len(json.dumps(m_int, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert message_utf8_bytes(m_bool) == len(json.dumps(m_bool, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert message_utf8_bytes(m_float) == len(json.dumps(m_float, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert message_utf8_bytes(m_int) != message_utf8_bytes(m_bool)

    # Mutate flat message dict in place repeatedly -> must NEVER return stale count.
    msg: dict[str, Any] = {"role": "user", "content": "short"}
    assert payload_utf8_bytes([msg]) == _uncached_payload_bytes([msg])

    msg["content"] = "much longer content with 中文字符 🚀" * 5
    assert payload_utf8_bytes([msg]) == _uncached_payload_bytes([msg])

    msg["extra_field"] = 123456
    assert payload_utf8_bytes([msg]) == _uncached_payload_bytes([msg])

    del msg["extra_field"]
    msg["role"] = "assistant"
    assert payload_utf8_bytes([msg]) == _uncached_payload_bytes([msg])


def test_nested_message_in_place_mutation_never_produces_stale_count():
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}},
        ],
    }
    first = payload_utf8_bytes([msg])
    assert first == _uncached_payload_bytes([msg])

    msg["tool_calls"][0]["function"]["arguments"] = '{"command":"cat /etc/passwd && echo 中文"}'
    second = payload_utf8_bytes([msg])
    assert second == _uncached_payload_bytes([msg])
    assert second > first


def test_text_utf8_bytes_bounded_cache_and_oversized_strings():
    _cached_text_utf8_bytes.cache_clear()
    for i in range(_ESTIMATION_CACHE_SIZE + 100):
        sample = f"chunk-{i}-中文"
        assert text_utf8_bytes(sample) == len(sample.encode("utf-8"))
    assert _cached_text_utf8_bytes.cache_info().currsize <= _ESTIMATION_CACHE_SIZE

    oversized = "中文" * 20000
    assert text_utf8_bytes(oversized) == len(oversized.encode("utf-8"))


# ── 2. CoW Isolation ─────────────────────────────────────────────────────────


def test_compaction_cow_isolation():
    original = [
        {"role": "tool", "tool_call_id": f"c{i}", "name": "read_file", "content": "x" * 500}
        for i in range(6)
    ]
    snapshot = json.loads(json.dumps(original))

    compacted, changed, _ = micro_compact_messages(original, keep_recent=1)
    assert changed is True
    assert original == snapshot

    compacted.append({"role": "user", "content": "appended"})
    compacted[0]["content"] = "mutated-cleared"
    assert original == snapshot

    # Rollback path also preserves original untouched.
    rolled_back, changed_rb, meta_rb = micro_compact_messages(
        original, keep_recent=1, estimate_tokens=lambda _m: 100, min_saved_tokens=500,
    )
    assert changed_rb is False
    assert meta_rb["rolled_back"] is True
    rolled_back.append({"role": "user", "content": "extra"})
    assert original == snapshot

    # compact_messages_to_fit & maybe_auto_compact_messages list isolation.
    fitted, _, _ = compact_messages_to_fit(original, lambda _m, _o: True)
    fitted.append({"role": "user", "content": "after-fit"})
    assert original == snapshot

    auto_out, _, _ = maybe_auto_compact_messages(
        original, estimate_input_tokens=lambda _m: 10, context_window_tokens=1000,
    )
    auto_out.pop()
    assert original == snapshot


def test_runtime_loop_cow_isolates_messages_from_model_mutation():
    initial = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c0", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
        {"role": "user", "content": "original user prompt"},
    ]
    snapshot = json.loads(json.dumps(initial))

    class MutatingModel:
        output_token_limit = 64

        def estimate_request_tokens(self, messages, output_tokens=0):
            return len(messages) * 10 + output_tokens

        def complete(self, messages):
            messages[0]["tool_calls"][0]["function"]["name"] = "tampered"
            messages[1]["content"] = "tampered"
            messages.append({"role": "user", "content": "injected"})
            return ModelResponse(
                text="done",
                history_items=({"role": "assistant", "content": "done"},),
            )

        def complete_with_context(self, messages, _ctx):
            return self.complete(messages)

        @staticmethod
        def format_tool_results(_results):
            return ()

    class NoopTools:
        def execute(self, _call):
            return "ok"

    rt = AgentRuntime(
        MutatingModel(), NoopTools(), [json.loads(json.dumps(m)) for m in initial],
        context_window_tokens=10000,
    )
    res = rt.run()
    assert res.status == RunStatus.COMPLETED
    assert rt.messages[:2] == snapshot


# ── 3. Event-Driven Wait Responsiveness ──────────────────────────────────────


def test_scoped_cancel_wait_wakes_promptly():
    parent = threading.Event()
    scope_no_sibling = _ScopedCancel(parent)
    timer = threading.Timer(0.015, parent.set)
    timer.start()
    try:
        t0 = time.perf_counter()
        assert scope_no_sibling.wait(timeout=2.0) is True
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0
    finally:
        timer.cancel()

    parent2 = threading.Event()
    sibling2 = threading.Event()
    scope_with_sibling = _ScopedCancel(parent2, sibling2)
    timer2 = threading.Timer(0.015, sibling2.set)
    timer2.start()
    try:
        t0 = time.perf_counter()
        assert scope_with_sibling.wait(timeout=2.0) is True
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0
    finally:
        timer2.cancel()


def test_run_bash_fast_exit_and_cancel_responsiveness():
    with tempfile.TemporaryDirectory() as tmp:
        ev = threading.Event()
        timings_ms: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            out = ctf_shell.run_bash("echo quick", timeout=10, cancel_event=ev, work_dir=tmp)
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
            assert "quick" in out
        mean_ms = sum(timings_ms) / len(timings_ms)
        if os.name == "nt":
            # One cold Windows Git Bash launch can exceed 250ms; the batch mean
            # still detects a polling tail without treating that outlier as a regression.
            assert mean_ms < 300.0
        else:
            # No 25ms/50ms/100ms polling tail latency on fast commands.
            assert min(timings_ms) < 25.0
            assert mean_ms < 60.0

        # Cancel wakes quickly and preserves TemporaryFile captured output.
        cancel_ev = threading.Event()
        ready_file = Path(tmp) / "cancel_ready"
        cancel_set_at: list[float] = []

        def trigger_after_ready() -> None:
            deadline = time.monotonic() + 2.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            cancel_set_at.append(time.perf_counter())
            cancel_ev.set()

        watcher = threading.Thread(target=trigger_after_ready, daemon=True)
        watcher.start()
        try:
            python_bin = shlex.quote(Path(sys.executable).as_posix())
            ready_posix = ready_file.as_posix()
            cmd = (
                f"{python_bin} -c 'import pathlib, sys, time; "
                f"print(\"before-cancel\", flush=True); "
                f"pathlib.Path(sys.argv[1]).write_text(\"1\"); "
                f"time.sleep(5)' {shlex.quote(ready_posix)}"
            )
            out = ctf_shell.run_bash(cmd, timeout=10, cancel_event=cancel_ev, work_dir=tmp)
            finished_at = time.perf_counter()
            watcher.join(timeout=2)
            assert cancel_set_at
            elapsed_ms = (finished_at - cancel_set_at[0]) * 1000.0
            assert "[CANCELLED]" in out
            assert "before-cancel" in out
            assert elapsed_ms < (600.0 if os.name == "nt" else 250.0)
        finally:
            cancel_ev.set()
            watcher.join(timeout=1)


# ── 4. Pre-Tool Hook Auth Dedup & Security Invariants ────────────────────────


class _CountingPolicy:
    pass


def test_hook_auth_dedup_skips_when_unchanged_and_reruns_on_mutation():
    # Verify exact built-in CapabilityPolicy skips duplicate auth when unchanged.
    auth_calls: list[str] = []
    policy = CapabilityPolicy(
        {"filesystem.read"},
        deny_rules=(DenyRule("read_file", "*secret*", "deny_secret"),),
    )
    orig_authorize = CapabilityPolicy.authorize

    # Use a spy on RuntimeHooks + Spy wrapper around ToolExecutionMixin._policy_decision.
    class SpyHost(ToolExecutionMixin):
        def __init__(self, pol, hooks):
            self.tool_specs = dict(TOOL_SPECS)
            self.session_id = "s1"
            self.run_id = "r1"
            self.workspace = ""
            self.policy = pol
            self.hooks = hooks
            self.journal = None
            self.tools = type("T", (), {"execute": lambda _s, c: f"ok:{c.arguments['path']}"})()
            self.cancel_event = threading.Event()
            self.max_parallel_tools = 2
            self._prepared_calls = {}
            self._tool_timings = {}
            self._sibling_cancel = threading.Event()
            self._sequence = 0
            self._journal_error = ""
            self.events: list[tuple[str, dict]] = []
            self.policy_calls = 0

        def _stop_status(self):
            return None

        def _emit(self, kind, **fields):
            self.events.append((kind, fields))

        def _append(self, _items):
            pass

        def _policy_decision(self, call, spec):
            self.policy_calls += 1
            auth_calls.append(call.id)
            return super()._policy_decision(call, spec)

    # 1) Unchanged with noop hook: 1 authorize call instead of 3!
    host_noop = SpyHost(policy, RuntimeHooks())
    results = host_noop._execute_calls([ToolCall("c1", "read_file", {"path": "public.txt"})])
    assert results[0].status == "completed"
    assert host_noop.policy_calls == 1
    assert any(kind == "tool_authorization_rechecked" for kind, _ in host_noop.events)

    # 2) Unchanged with active before_tool hook returning allow=True: still 1 authorize call!
    host_passthrough = SpyHost(
        policy,
        RuntimeHooks(before_tool=lambda _ctx: ToolHookDecision(True)),
    )
    results2 = host_passthrough._execute_calls([ToolCall("c2", "read_file", {"path": "public.txt"})])
    assert results2[0].status == "completed"
    assert host_passthrough.policy_calls == 1

    # 3) Hook mutates arguments into a denied path -> auth MUST re-run and reject!
    host_mut_args = SpyHost(
        policy,
        RuntimeHooks(before_tool=lambda _ctx: ToolHookDecision(True, arguments={"path": "secret.txt"})),
    )
    results3 = host_mut_args._execute_calls([ToolCall("c3", "read_file", {"path": "public.txt"})])
    assert results3[0].status == "rejected"
    assert host_mut_args.policy_calls == 2

    # 4) Hook revokes capability without mutating arguments -> auth MUST re-run and reject!
    revocable = CapabilityPolicy({"filesystem.read"})

    def revoke(_ctx):
        revocable.capabilities = frozenset()
        return ToolHookDecision(True)

    host_revoke = SpyHost(revocable, RuntimeHooks(before_tool=revoke))
    results4 = host_revoke._execute_calls([
        ToolCall("c4", "read_file", {"path": "public.txt"}),
        ToolCall("c5", "read_file", {"path": "other.txt"}),
    ])
    assert [r.status for r in results4] == ["rejected", "rejected"]
    # c4: preflight (1) + recheck (1); c5: preflight (1) + preflight_hook recheck (1) = 4 (NOT skipped!)
    assert host_revoke.policy_calls == 4

    # 5) Nested in-place argument mutation after preflight -> auth MUST re-run!
    nested_spec = ToolSpec("custom", ("opts",), effect=ToolEffect.READ, read_only=True)
    host_nested = SpyHost(AllowAllPolicy(), RuntimeHooks())
    host_nested.tool_specs["custom"] = nested_spec
    nested_call = ToolCall("c6", "custom", {"opts": {"k": ["v1"]}})
    decision = AllowAllPolicy().authorize(
        # Build decision for pre-mutation args
        __import__("oi_core.policy", fromlist=["PolicyRequest"]).PolicyRequest(
            "s1", "r1", "", nested_call, nested_spec
        )
    )
    assert decision.action == PolicyAction.ALLOW
    host_nested._auth_cache = {
        "c6": (nested_call, {"opts": {"k": ["v1"]}}, nested_spec, host_nested._policy_state_key(nested_spec), decision)
    }
    nested_call.arguments["opts"]["k"].append("tampered")
    blocked = host_nested._recheck_authorization(nested_call, nested_spec, decision, None)
    assert blocked is not None
    assert blocked.status == "rejected"
    assert host_nested.policy_calls == 1
    assert orig_authorize is not None
