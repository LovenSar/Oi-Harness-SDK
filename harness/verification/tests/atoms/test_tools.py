"""Tool execution atoms: preflight, authorization, scheduling, bounded output.

The mixin is exercised through a minimal host that provides only the fields the
production runtime injects. Every test is deterministic: no network, no real
sleep except the one explicit concurrency probe.
"""
from __future__ import annotations

import threading
import time

import pytest
from pydantic import BaseModel, ConfigDict, field_validator
from typing_extensions import Literal, TypedDict

from oi_core.contracts import ProtocolError, ToolCall, ToolHookDecision, ToolResult
from oi_core.engine.tools import ToolExecutionMixin, _ScopedCancel
from oi_core.policy import (
    AllowAllPolicy,
    PolicyAction,
    PolicyDecision,
    PolicyRequest,
    arguments_digest,
)
from oi_core.tools._core import (
    TOOL_SPECS, ToolEffect, ToolInputContract, ToolSpec,
)


class _DeclaredToolArgument(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    tool: Literal["payload"]


class _NormalizedToolArgument(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    value: Literal["initial-normalized", "hook-normalized"]


def _increment(value):
    return value + 1


def _raise_validator(_value):
    raise RuntimeError("validator-private-detail")


class _IncrementedArgument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    value: int

    @field_validator("value")
    @classmethod
    def increment_value(cls, value):
        return _increment(value)


class _FailingValidatorArgument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    value: int

    @field_validator("value")
    @classmethod
    def fail_value(cls, value):
        return _raise_validator(value)


class _Hooks:
    """Hook bus double. Returning a decision or raising covers both contracts."""

    def __init__(self, fn=None):
        self.fn = fn or (lambda name, *args: ToolHookDecision(allow=True))
        self.seen: list[str] = []

    def call(self, name, *args):
        self.seen.append(name)
        return self.fn(name, *args)


class _Journal:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.requests: list[tuple[str, PolicyAction]] = []

    def record_approval_request(self, session_id, run_id, call, decision,
                                *, original_arguments=None):
        if self.fail:
            raise OSError("disk full")
        self.requests.append((call.id, decision.action))


class _Tools:
    def __init__(self, fn=None):
        self.fn = fn or (lambda call, scope=None: "ok")
        self.calls: list[ToolCall] = []

    def execute(self, call):
        self.calls.append(call)
        return self.fn(call)


def _raise(message):
    """Return an executor that always fails with ``message``."""
    def fn(*_args, **_kwargs):
        raise RuntimeError(message)
    return fn


class _Host(ToolExecutionMixin):
    """Minimal runtime host: only the attributes the mixin actually reads."""

    def __init__(self, *, workspace="", specs=None, policy=None, hooks=None,
                 journal=None, tools=None, max_parallel=4):
        self.tool_specs = dict(TOOL_SPECS) if specs is None else dict(specs)
        self.session_id = "s1"
        self.run_id = "r1"
        self.workspace = workspace
        self.policy = AllowAllPolicy() if policy is None else policy
        self.hooks = _Hooks() if hooks is None else hooks
        self.journal = journal
        self.tools = _Tools() if tools is None else tools
        self.cancel_event = threading.Event()
        self.max_parallel_tools = max_parallel
        self._prepared_calls = {}
        self._tool_timings = {}
        self._sibling_cancel = threading.Event()
        self._sequence = 0
        self._journal_error = ""
        self._stop = None
        self.events: list[tuple[str, dict]] = []
        self.appended: list[tuple] = []

    def _stop_status(self):
        return self._stop

    def _emit(self, kind, **fields):
        self.events.append((kind, fields))

    def _append(self, items):
        self.appended.append(items)


def _call(call_id="c1", name="read_file", arguments=None, ordinal=0):
    return ToolCall(call_id, name, arguments if arguments is not None else {"path": "x"},
                    ordinal)


def _decision(action, call, workspace="test-ws"):
    """Build a decision that passes the mixin's context fingerprint check."""
    return PolicyDecision(
        action, "v1", "test-rule", arguments_sha256=arguments_digest(call),
        workspace=workspace, call_id=call.id, tool_name=call.name,
    )


class _FixedPolicy:
    version = "v1"

    def __init__(self, action=None, *, raise_error=False, wrong="", shaped=True):
        self.action = action
        self.raise_error = raise_error
        self.wrong = wrong
        self.shaped = shaped

    def authorize(self, request):
        if self.raise_error:
            raise RuntimeError("policy offline")
        if not self.shaped:
            return object()
        return PolicyDecision(
            self.action or PolicyAction.ALLOW, "v1", "rule", reason="fixed",
            arguments_sha256=self.wrong or arguments_digest(request.call),
            workspace=request.workspace, call_id=request.call.id,
            tool_name=request.call.name,
        )


class _MapPolicy:
    """Choose an action per call id so batch approval holds can be tested."""

    version = "v1"

    def __init__(self, actions):
        self.actions = actions

    def authorize(self, request):
        return PolicyDecision(
            self.actions.get(request.call.id, PolicyAction.ALLOW), "v1", "rule",
            reason="mapped", arguments_sha256=arguments_digest(request.call),
            workspace=request.workspace, call_id=request.call.id,
            tool_name=request.call.name,
        )


# ── 有效：预检 ────────────────────────────────────────────────────────────


def test_preflight_rejects_unknown_tool():
    result, decision = _Host()._preflight(_call(name="nope", arguments={}))
    assert result.status == "rejected"
    assert "unknown tool" in result.error
    assert decision is None


def test_preflight_resolves_alias_and_records_canonical_name():
    host = _Host(specs={"rf": ToolSpec("rf", ("path",), aliases=("read",))})
    call = _call(name="read", arguments={"path": "x"})

    result, decision = host._preflight(call)

    assert result is None and decision is not None
    assert host._prepared_calls["c1"].name == "rf"
    assert any(kind == "tool_alias" for kind, _ in host.events)


def test_preflight_uses_global_validator_for_known_spec():
    result, _ = _Host()._preflight(_call(arguments={}))
    assert result.status == "rejected"
    assert "path must be text" in result.error


def test_preflight_checks_required_fields_for_custom_spec():
    host = _Host(specs={"t": ToolSpec("t", ("a", "b"))})
    result, _ = host._preflight(_call(name="t", arguments={"a": 1}))
    assert result.status == "rejected"
    assert "missing required fields: b" in result.error


def test_preflight_rejects_unknown_argument_for_custom_spec():
    host = _Host(specs={"t": ToolSpec("t", ("path",), optional=("limit",))})
    result, _ = host._preflight(
        _call(name="t", arguments={"path": "x", "admin": True}))
    assert result.status == "rejected"
    assert "unexpected argument(s) for t: admin" in result.error


def test_preflight_rejects_wrong_required_type_for_custom_spec():
    host = _Host(specs={"t": ToolSpec("t", ("path",), optional=("limit",))})
    result, _ = host._preflight(
        _call(name="t", arguments={"path": ["wrong-type"]}))
    assert result.status == "rejected"
    assert "path must be text" in result.error


def test_custom_tool_argument_is_validated_and_preserved_separately_from_tool_name():
    class RecordingPolicy(AllowAllPolicy):
        def __init__(self):
            super().__init__()
            self.arguments = []

        def authorize(self, request):
            self.arguments.append(dict(request.call.arguments))
            return super().authorize(request)

    policy = RecordingPolicy()
    tools = _Tools(lambda call: call.arguments["tool"])
    spec = ToolSpec(
        "custom", input_contract=ToolInputContract(_DeclaredToolArgument))
    host = _Host(specs={"custom": spec}, policy=policy, tools=tools)
    results = host._execute_calls([
        _call(name="custom", arguments={"tool": "payload"}),
    ])

    assert results[0].status == "completed"
    assert results[0].output == "payload"
    assert policy.arguments and all(
        arguments == {"tool": "payload"} for arguments in policy.arguments)
    assert dict(tools.calls[0].arguments) == {"tool": "payload"}

    extra = _Host(specs={"custom": ToolSpec("custom", ("path",))})
    rejected, _ = extra._preflight(_call(
        name="custom", arguments={"path": "x", "tool": "shadowed"}))
    assert rejected.status == "rejected"
    assert "unexpected argument(s) for custom: tool" in rejected.error


def test_non_idempotent_normalizer_runs_once_and_hook_arguments_are_rechecked():
    class RecordingPolicy(AllowAllPolicy):
        def __init__(self):
            super().__init__()
            self.arguments = []

        def authorize(self, request):
            self.arguments.append(dict(request.call.arguments))
            return super().authorize(request)

    def make_normalizer(observed):
        def normalize(arguments):
            observed.append(dict(arguments))
            values = {
                "initial": "initial-normalized",
                "hook": "hook-normalized",
                "illegal": "invalid",
                # A second normalization would conceal the invalid hook value.
                "invalid": "hook-normalized",
            }
            return {"value": values.get(arguments.get("value"), "invalid")}
        return normalize

    normalized_inputs = []
    spec = ToolSpec(
        "normalize_once",
        input_contract=ToolInputContract(
            _NormalizedToolArgument, make_normalizer(normalized_inputs)))
    policy = RecordingPolicy()
    tools = _Tools(lambda call: call.arguments["value"])
    hooks = _Hooks(lambda name, *_args: (
        ToolHookDecision(allow=True, arguments={"value": "hook"})
        if name == "before_tool" else ToolHookDecision(allow=True)))
    host = _Host(specs={"normalize_once": spec}, policy=policy,
                 hooks=hooks, tools=tools)
    completed, = host._execute_calls([
        _call(name="normalize_once", arguments={"value": "initial"}),
    ])

    assert completed.status == "completed"
    assert completed.output == "hook-normalized"
    assert normalized_inputs == [{"value": "initial"}, {"value": "hook"}]
    assert {"value": "initial-normalized"} in policy.arguments
    assert {"value": "hook-normalized"} in policy.arguments
    assert dict(tools.calls[0].arguments) == {"value": "hook-normalized"}

    invalid_inputs = []
    invalid_spec = ToolSpec(
        "normalize_once",
        input_contract=ToolInputContract(
            _NormalizedToolArgument, make_normalizer(invalid_inputs)))
    invalid_policy = RecordingPolicy()
    invalid_tools = _Tools()
    invalid_hooks = _Hooks(lambda name, *_args: (
        ToolHookDecision(allow=True, arguments={"value": "illegal"})
        if name == "before_tool" else ToolHookDecision(allow=True)))
    invalid_host = _Host(
        specs={"normalize_once": invalid_spec}, policy=invalid_policy,
        hooks=invalid_hooks, tools=invalid_tools)
    rejected, = invalid_host._execute_calls([
        _call("invalid", "normalize_once", {"value": "initial"}),
    ])

    assert rejected.status == "rejected"
    assert invalid_inputs == [{"value": "initial"}, {"value": "illegal"}]
    assert invalid_policy.arguments and all(
        arguments == {"value": "initial-normalized"}
        for arguments in invalid_policy.arguments)
    assert invalid_tools.calls == []


def test_adapter_validated_arguments_reach_policy_and_executor():
    class RecordingPolicy(AllowAllPolicy):
        def __init__(self):
            super().__init__()
            self.arguments = []

        def authorize(self, request):
            self.arguments.append(dict(request.call.arguments))
            return super().authorize(request)

    policy = RecordingPolicy()
    tools = _Tools(lambda call: str(call.arguments["value"]))
    host = _Host(
        specs={"increment": ToolSpec(
            "increment", input_contract=ToolInputContract(_IncrementedArgument))},
        policy=policy, tools=tools)

    result, = host._execute_calls([
        _call(name="increment", arguments={"value": 4}),
    ])

    assert result.status == "completed"
    assert result.output == "5"
    assert policy.arguments and all(arguments == {"value": 5}
                                    for arguments in policy.arguments)
    assert dict(tools.calls[0].arguments) == {"value": 5}


def test_normalizer_and_validator_exceptions_are_safe_and_batch_local():
    def fail_normalizer(_arguments):
        raise RuntimeError("normalizer-private-detail")

    specs = {
        "normalizer_failure": ToolSpec(
            "normalizer_failure",
            input_contract=ToolInputContract(_NormalizedToolArgument, fail_normalizer)),
        "validator_failure": ToolSpec(
            "validator_failure",
            input_contract=ToolInputContract(_FailingValidatorArgument)),
        "ok": ToolSpec("ok", required=("path",)),
    }
    tools = _Tools()
    host = _Host(specs=specs, tools=tools)

    results = host._execute_calls([
        _call("normalizer", "normalizer_failure", {"value": "value"}),
        _call("validator", "validator_failure", {"value": 2}),
        _call("ok", "ok", {"path": "safe"}),
    ])

    assert [result.status for result in results] == [
        "rejected", "rejected", "completed"]
    assert "normalization failed" in results[0].error
    assert "validation failed" in results[1].error
    assert "private-detail" not in results[0].error + results[1].error
    assert [call.id for call in tools.calls] == ["ok"]


def test_custom_arrays_are_declared_and_follow_normal_preflight_policy():
    spec = ToolSpec("convert", ("rows", "format"), ("columns",),
                    array_fields=("rows", "columns"))
    host = _Host(specs={"convert": spec})
    args = {"format": "csv", "rows": [["a", "b"], ["c", "d"]]}
    call = _call(name="convert", arguments=args)
    result, decision = host._preflight(call)
    assert result is None and decision.action is PolicyAction.ALLOW
    assert call.arguments == args
    for field, value in [("rows", "abc"), ("rows", None), ("columns", {}), ("format", [])]:
        result, _ = host._preflight(_call(name="convert", arguments={**args, field: value}))
        assert result.status == "rejected" and field in result.error
    denied = _Host(specs={"convert": spec}, policy=_FixedPolicy(PolicyAction.DENY))
    result, _ = denied._preflight(call)
    assert result.status == "rejected"


def test_compatibility_normalization_is_shared_by_policy_and_execution():
    class RecordingPolicy(AllowAllPolicy):
        def __init__(self):
            super().__init__()
            self.calls = []

        def authorize(self, request):
            self.calls.append((dict(request.call.arguments),
                               arguments_digest(request.call)))
            return super().authorize(request)

    policy = RecordingPolicy()
    tools = _Tools()
    observed = []

    def hook(name, context):
        if name != "before_tool":
            return ToolHookDecision(allow=True)
        observed.append(dict(context.arguments))
        return ToolHookDecision(allow=True, arguments={
            "commands": '[{"command":"second","timeout":1.5}]',
            "max_parallel": 2,
        })

    host = _Host(policy=policy, hooks=_Hooks(hook), tools=tools)
    call = ToolCall("batch", "bash_batch", {
        "commands": '{"command":"first","timeout":1.5}',
        "max_parallel": 4,
    })
    result, = host._execute_calls([call])

    assert result.status == "completed"
    assert observed == [{"commands": ({"command": "first", "timeout": 1.5},),
                         "max_parallel": 4}]
    original = {"commands": [{"command": "first", "timeout": 1.5}],
                "max_parallel": 4}
    replacement = {"commands": [{"command": "second", "timeout": 1.5}],
                   "max_parallel": 2}
    assert [entry[0] for entry in policy.calls] == [
        original, original, replacement, replacement,
    ]
    assert len(tools.calls) == 1
    assert dict(tools.calls[0].arguments) == policy.calls[-1][0]
    assert all(digest == arguments_digest(ToolCall("batch", "bash_batch", arguments))
               for arguments, digest in policy.calls)
    assert policy.calls[-1][1] == arguments_digest(tools.calls[0])


def test_input_parse_error_and_valid_custom_raw_keep_mixed_batch_pairing():
    tools = _Tools()
    host = _Host(specs={"custom": ToolSpec("custom", optional=("_raw",))},
                 tools=tools)
    malformed = ToolCall(
        "bad-call", "custom", {}, argument_error=(
            "Error: tool arguments contain incomplete or invalid JSON. "
            "Return a complete JSON object."))
    legitimate_raw = ToolCall("raw-call", "custom", {"_raw": "application value"})

    results = host._execute_calls([malformed, legitimate_raw])

    assert [item.call_id for item in results] == ["bad-call", "raw-call"]
    assert results[0].status == "rejected" and "complete JSON object" in results[0].error
    assert results[0].output == results[0].error
    assert results[0].side_effect_unknown is False
    assert results[1].status == "completed"
    assert [call.id for call in tools.calls] == ["raw-call"]
    assert tools.calls[0].arguments["_raw"] == "application value"


@pytest.mark.parametrize("fields", ["rows", ("missing",), ("rows", "rows"), (1,)])
def test_array_declarations_must_name_unique_registered_fields(fields):
    with pytest.raises(ValueError, match="array_fields"):
        ToolSpec("convert", ("rows",), array_fields=fields)


def test_preflight_allow_returns_decision_only():
    host = _Host()
    result, decision = host._preflight(_call())
    assert result is None
    assert decision is not None and decision.action is PolicyAction.ALLOW


def test_preflight_deny_returns_rejected():
    host = _Host(policy=_FixedPolicy(PolicyAction.DENY))
    result, decision = host._preflight(_call())
    assert result.status == "rejected"
    assert "not authorized" in result.output
    assert decision.action is PolicyAction.DENY


def test_preflight_approval_records_decision():
    journal = _Journal()
    host = _Host(policy=_FixedPolicy(PolicyAction.REQUIRE_APPROVAL), journal=journal)

    result, decision = host._preflight(_call())

    assert result.status == "approval_required"
    assert journal.requests == [("c1", PolicyAction.REQUIRE_APPROVAL)]
    assert decision.action is PolicyAction.REQUIRE_APPROVAL


# ── 有效：单调用执行 ──────────────────────────────────────────────────────


def test_execute_one_wraps_text_result():
    host = _Host()
    call = _call()
    result = host._execute_one(call, _decision(PolicyAction.ALLOW, call, host.workspace))
    assert result.status == "completed"
    assert result.output == "ok"


def test_execute_one_preserves_tool_result_object():
    host = _Host(tools=_Tools(lambda call: ToolResult(call.id, call.name, "done")))
    call = _call()
    result = host._execute_one(call, _decision(PolicyAction.ALLOW, call, host.workspace))
    assert result.output == "done" and result.status == "completed"


def test_execute_one_turns_exception_into_failed_result():
    host = _Host(tools=_Tools(_raise("kaput")))
    call = _call()
    result = host._execute_one(call, _decision(PolicyAction.ALLOW, call, host.workspace))
    assert result.status == "failed"
    assert result.output == "Error: tool execution failed"
    assert "RuntimeError: kaput" in result.error


@pytest.mark.parametrize("effect,unknown", [
    (ToolEffect.READ, False),
    (ToolEffect.WRITE, True),
    (ToolEffect.IRREVERSIBLE, True),
    (ToolEffect.UNKNOWN, True),
])
def test_failure_marks_side_effects_only_for_mutating_tools(effect, unknown):
    spec = ToolSpec("t", effect=effect)
    host = _Host(specs={"t": spec}, tools=_Tools(_raise("x")))
    call = _call(name="t", arguments={})
    result = host._execute_one(call, _decision(PolicyAction.ALLOW, call, host.workspace))
    assert result.side_effect_unknown is unknown


# ── 有效：输出边界 ──────────────────────────────────────────────────────────


def test_bound_output_keeps_short_text():
    host = _Host()
    result = ToolResult("c1", "read_file", "short")
    assert host._bound_tool_output(_call(), result) is result


def test_bound_output_truncates_without_workspace():
    limit = 200
    host = _Host(specs={"t": ToolSpec("t", max_output_chars=limit)})
    result = ToolResult("c1", "t", "x" * 500)

    bounded = host._bound_tool_output(_call(name="t", arguments={}), result)

    assert bounded.status == "failed"
    assert bounded.artifact_uri == ""
    assert "[output truncated" in bounded.output
    assert "no workspace" in bounded.error
    assert len(bounded.output) <= limit


def test_bound_output_spills_to_artifact(tmp_path):
    limit = 10
    host = _Host(specs={"t": ToolSpec("t", max_output_chars=limit)}, workspace=str(tmp_path))
    result = ToolResult("c1", "t", "y" * 50)

    bounded = host._bound_tool_output(_call(name="t", arguments={}), result)

    assert bounded.artifact_uri
    from pathlib import Path
    assert Path(bounded.artifact_uri).read_text(encoding="utf-8") == "y" * 50
    # 缺口回归：spill 触发后输出总量也不得超过 max_output_chars。
    assert len(bounded.output) <= limit


def test_spill_preview_fits_normal_limit(tmp_path):
    """Header fits inside the limit, so the resource layer itself must bound."""
    limit = 400
    host = _Host(specs={"t": ToolSpec("t", max_output_chars=limit)}, workspace=str(tmp_path))
    result = ToolResult("c1", "t", "z" * 900)

    bounded = host._bound_tool_output(_call(name="t", arguments={}), result)

    assert len(bounded.output) <= limit
    assert "use read_file on this path" in bounded.output
    assert bounded.status == "completed"


def test_spill_non_os_error_still_truncates(monkeypatch):
    """非 OSError 落盘异常也必须降级为截断，不能冒泡丢掉正文。"""
    import oi_core.engine.tools as tools_module

    def boom(*_args, **_kwargs):
        raise UnicodeEncodeError("utf-8", "x", 0, 1, "boom")

    monkeypatch.setattr(tools_module, "spill_output", boom)
    limit = 200
    host = _Host(specs={"t": ToolSpec("t", max_output_chars=limit)}, workspace="C:/work")
    bounded = host._bound_tool_output(_call(name="t", arguments={}),
                                      ToolResult("c1", "t", "y" * 500))

    assert bounded.status == "failed"
    assert bounded.output.startswith("y" * 100)
    assert "[output truncated" in bounded.output
    assert "UnicodeEncodeError" in bounded.error
    assert bounded.artifact_uri == ""
    assert len(bounded.output) <= limit


def test_spill_os_error_still_truncates(monkeypatch):
    import oi_core.engine.tools as tools_module

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(tools_module, "spill_output", denied)
    limit = 200
    host = _Host(specs={"t": ToolSpec("t", max_output_chars=limit)}, workspace="C:/work")
    bounded = host._bound_tool_output(_call(name="t", arguments={}),
                                      ToolResult("c1", "t", "y" * 500))

    assert bounded.status == "failed"
    assert "PermissionError" in bounded.error
    assert len(bounded.output) <= limit


def test_execute_one_keeps_truncated_output_when_spill_crashes(monkeypatch, tmp_path):
    import oi_core.engine.tools as tools_module

    def boom(*_args, **_kwargs):
        raise RuntimeError("spill crashed")

    monkeypatch.setattr(tools_module, "spill_output", boom)
    limit = 200
    host = _Host(specs={"t": ToolSpec("t", max_output_chars=limit)},
                 workspace=str(tmp_path), tools=_Tools(lambda call: "z" * 500))
    call = _call(name="t", arguments={})
    result = host._execute_one(call, _decision(PolicyAction.ALLOW, call, host.workspace))

    assert result.status == "failed"
    assert result.output.startswith("z" * 100)
    assert "RuntimeError: spill crashed" in result.error
    assert len(result.output) <= limit


# ── 有效：调度 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("spec,expected", [
    (None, False),
    (ToolSpec("t", read_only=True, parallel_safe=True, effect=ToolEffect.READ), True),
    (ToolSpec("t", effect=ToolEffect.WRITE), False),
    (ToolSpec("t", concurrent_safe=True, effect=ToolEffect.WRITE), True),
])
def test_can_parallelize_rules(spec, expected):
    assert ToolExecutionMixin._can_parallelize(spec) is expected


def test_execute_batch_preserves_declaration_order():
    def worker(call):
        if call.id == "c1":
            time.sleep(0.05)
        return call.id

    host = _Host(tools=_Tools(worker))
    calls = [_call("c1", arguments={"path": "a"}), _call("c2", arguments={"path": "b"})]
    decisions = [_decision(PolicyAction.ALLOW, calls[0], host.workspace),
                 _decision(PolicyAction.ALLOW, calls[1], host.workspace)]

    results = host._execute_batch(calls, decisions)

    assert [result.call_id for result in results] == ["c1", "c2"]


def test_execute_calls_runs_single_call_serially():
    host = _Host(tools=_Tools(lambda call: "solo"))
    results = host._execute_calls([_call()])
    assert results[0].output == "solo"


def test_execute_calls_mixes_rejection_and_execution():
    host = _Host()
    calls = [_call("c1", name="nope", arguments={}), _call("c2", arguments={"path": "b"})]

    results = host._execute_calls(calls)

    assert results[0].status == "rejected"
    assert results[1].status == "completed"


def test_execute_calls_pauses_batch_on_approval():
    host = _Host(policy=_MapPolicy({"c1": PolicyAction.REQUIRE_APPROVAL}))
    calls = [_call("c1", arguments={"path": "a"}), _call("c2", arguments={"path": "b"})]

    results = host._execute_calls(calls)

    assert results[0].status == "approval_required"
    assert results[1].status == "blocked"
    assert host._sibling_cancel is None


def test_preflight_hook_appends_context_message():
    host = _Host(hooks=_Hooks(lambda name, *args: ToolHookDecision(
        allow=True, context={"hint": "look here"})))
    host._execute_calls([_call()])
    content = host.appended[0][0]["content"]
    assert content.startswith("[additional context]")
    assert '"hint"' in content


def test_preflight_hook_can_replace_arguments():
    tools = _Tools(lambda call: call.arguments["path"])
    host = _Host(hooks=_Hooks(lambda name, *args: (
        ToolHookDecision(allow=True, arguments={"path": "replaced"})
        if name == "before_tool" else ToolHookDecision(allow=True))),
        tools=tools)
    results = host._execute_calls([_call()])
    assert results[0].output == "replaced"
    assert tools.calls[0].arguments["path"] == "replaced"


# ── 鲁棒：取消与失败关闭 ────────────────────────────────────────────────────


def test_stopped_run_rejects_everything():
    host = _Host()
    host._stop = object()
    result, decision = host._preflight(_call())
    assert result.status == "cancelled" and decision is None


def test_policy_exception_fails_closed():
    host = _Host(policy=_FixedPolicy(raise_error=True))
    result, decision = host._preflight(_call())
    assert result.status == "rejected"
    assert "tool policy failed closed" in result.error
    assert decision is None


def test_policy_must_return_a_decision():
    host = _Host(policy=_FixedPolicy(shaped=False))
    result, _ = host._preflight(_call())
    assert result.status == "rejected"
    assert "must return PolicyDecision" in result.error


def test_policy_decision_for_other_arguments_is_rejected():
    host = _Host(policy=_FixedPolicy(PolicyAction.ALLOW, wrong="deadbeef"))
    result, _ = host._preflight(_call())
    assert result.status == "rejected"
    assert "different call context" in result.error


def test_hook_exception_blocks_execution():
    def hook(name, *args):
        if name == "before_tool":
            raise RuntimeError("hook down")
        return ToolHookDecision(allow=True)

    host = _Host(hooks=_Hooks(hook), tools=_Tools(lambda call: "must not run"))
    host._execute_calls([_call()])
    # 预检本身通过，before_tool 抛错后结果为 not_started。
    assert host.tools.calls == []


def test_hook_returning_non_decision_blocks_execution():
    host = _Host(hooks=_Hooks(lambda name, *args: "bad"),
                 tools=_Tools(lambda call: "must not run"))
    _result = host._execute_one(_call(), _decision(PolicyAction.ALLOW, _call(), host.workspace))
    assert _result.status == "completed"  # _execute_one 不跑 before_tool
    host._preflight_hook(_call())
    assert host.events[-1][0] == "tool_hook_error"


def test_blocking_hook_rejects_with_reason():
    def hook(name, *args):
        if name == "before_tool":
            return ToolHookDecision(allow=False, reason="dangerous")
        return ToolHookDecision(allow=True)

    host = _Host(hooks=_Hooks(hook), tools=_Tools(lambda call: "must not run"))
    results = host._execute_calls([_call()])
    assert results[0].status == "rejected"
    assert results[0].error == "dangerous"
    assert host.tools.calls == []


def test_journal_error_blocks_authorized_call():
    host = _Host()
    host._journal_error = "ledger down"
    result, _ = host._preflight(_call())
    assert result.status == "not_started"
    assert result.error == "ledger down"


def test_approval_persistence_failure_blocks_call():
    host = _Host(policy=_FixedPolicy(PolicyAction.REQUIRE_APPROVAL), journal=_Journal(fail=True))
    result, _ = host._preflight(_call())
    assert result.status == "not_started"
    assert result.error.startswith("approval request persistence failed:")


def test_executor_result_for_other_call_is_rejected():
    host = _Host(tools=_Tools(lambda call: ToolResult("other", call.name, "x")))
    call = _call()
    result = host._execute_one(call, _decision(PolicyAction.ALLOW, call, host.workspace))
    assert result.status == "failed"
    assert "mismatched result" in result.error


def test_executor_must_return_text_or_result():
    host = _Host(tools=_Tools(lambda call: 42))
    call = _call()
    result = host._execute_one(call, _decision(PolicyAction.ALLOW, call, host.workspace))
    assert result.status == "failed"
    assert "must return text or ToolResult" in result.error


def test_stale_authorization_is_rejected():
    """消融：去掉执行前复核，旧决策会带着被改过的参数继续执行。"""
    host = _Host()
    original = _call(arguments={"path": "a"})
    tampered = _call(arguments={"path": "b"})
    stale = _decision(PolicyAction.ALLOW, original, host.workspace)

    result = host._execute_one(tampered, stale)

    assert result.status == "rejected"
    assert "tool call changed after preflight" in result.error
    assert host.tools.calls == []


@pytest.mark.parametrize("status,unknown,expected", [
    ("failed", True, True),
    ("error", True, True),
    ("failed", False, True),  # 写类工具没有退出码的失败视为半途中断
    ("completed", True, False),
    ("completed", False, False),
])
def test_sibling_cancel_only_on_unknown_mutating_failure(status, unknown, expected):
    spec = ToolSpec("t", effect=ToolEffect.WRITE)
    assert ToolExecutionMixin._cancels_siblings(
        spec, ToolResult("c1", "t", "", status, side_effect_unknown=unknown)
    ) is expected


def test_known_nonzero_exit_does_not_cancel_siblings():
    spec = ToolSpec("t", effect=ToolEffect.WRITE)
    result = ToolResult("c1", "t", "", "failed", exit_code=2)
    assert ToolExecutionMixin._cancels_siblings(spec, result) is False


def test_sibling_cancel_ignores_parallel_safe_tools():
    spec = ToolSpec("t", read_only=True, parallel_safe=True, effect=ToolEffect.READ)
    assert ToolExecutionMixin._cancels_siblings(spec, ToolResult("c1", "t", "", "failed")) is False


def test_scoped_cancel_observes_sibling_event():
    parent, sibling = threading.Event(), threading.Event()
    scope = _ScopedCancel(parent, sibling)
    assert scope.is_set() is False
    sibling.set()
    assert scope.is_set() is True


def test_scoped_cancel_set_propagates_upward_and_sideways():
    parent, sibling = threading.Event(), threading.Event()
    scope = _ScopedCancel(parent, sibling)
    scope.set()
    assert parent.is_set() and sibling.is_set()


def test_execute_calls_empty_batch():
    assert _Host()._execute_calls([]) == []


# ── 高效 ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("persist_fails", [False, True])
def test_late_approval_is_recorded_and_stops_remaining_calls(persist_fails):
    checks = 0

    class Policy(_FixedPolicy):
        def authorize(self, request):
            nonlocal checks
            if request.call.id == "c1":
                checks += 1
                if checks == 3:
                    return _decision(PolicyAction.REQUIRE_APPROVAL, request.call,
                                     request.workspace)
            return super().authorize(request)

    spec = ToolSpec("counter", effect=ToolEffect.WRITE)
    journal = _Journal(fail=persist_fails)
    host = _Host(specs={spec.name: spec}, policy=Policy(), journal=journal)
    results = host._execute_calls([_call("c1", spec.name, {}), _call("c2", spec.name, {})])

    assert host.tools.calls == []
    assert results[1].status == "cancelled" and results[1].error == "not started"
    if persist_fails:
        assert results[0].status == "not_started"
        assert results[0].error.startswith("approval request persistence failed:")
    else:
        assert results[0].status == "approval_required"
        assert journal.requests == [("c1", PolicyAction.REQUIRE_APPROVAL)]


@pytest.mark.parametrize("concurrent_safe", [False, True])
def test_unknown_result_stops_queued_calls(concurrent_safe):
    spec = ToolSpec("counter", effect=ToolEffect.WRITE, concurrent_safe=concurrent_safe)
    tools = _Tools(lambda call: ToolResult(
        call.id, call.name, "unconfirmed", status="completed", side_effect_unknown=True))
    host = _Host(specs={spec.name: spec}, tools=tools, max_parallel=1)

    results = host._execute_calls([_call("c1", spec.name, {}), _call("c2", spec.name, {})])

    assert [call.id for call in tools.calls] == ["c1"]
    assert results[0].side_effect_unknown
    assert results[1].status == "cancelled" and results[1].error == "not started"


def test_late_approval_stops_parallel_peer_before_approval_record_is_written():
    recorder_entered = threading.Event()
    peer_finished = threading.Event()
    checks = {"c1": 0, "c2": 0}

    class Journal(_Journal):
        def record_approval_request(self, *args, **kwargs):
            recorder_entered.set()
            assert peer_finished.wait(3)
            super().record_approval_request(*args, **kwargs)

    class Policy(_FixedPolicy):
        def authorize(self, request):
            call = request.call
            checks[call.id] += 1
            if checks[call.id] == 3:
                if call.id == "c1":
                    return _decision(PolicyAction.REQUIRE_APPROVAL, call, request.workspace)
                assert recorder_entered.wait(3)
            return super().authorize(request)

    class Host(_Host):
        def _timed_execute_one(self, call, decision):
            result = super()._timed_execute_one(call, decision)
            if call.id == "c2":
                peer_finished.set()
            return result

    spec = ToolSpec("counter", effect=ToolEffect.WRITE, concurrent_safe=True)
    journal = Journal()
    host = Host(specs={spec.name: spec}, policy=Policy(), journal=journal, max_parallel=2)
    results = host._execute_calls([_call("c1", spec.name, {}), _call("c2", spec.name, {})])

    assert host.tools.calls == []
    assert [result.status for result in results] == ["approval_required", "cancelled"]
    assert journal.requests == [("c1", PolicyAction.REQUIRE_APPROVAL)]


def test_cancellation_in_final_authorization_prevents_dispatch():
    checks = 0

    class Policy(_FixedPolicy):
        def authorize(self, request):
            nonlocal checks
            checks += 1
            if checks == 3:
                host.cancel_event.set()
            return super().authorize(request)

    host = _Host(policy=Policy())
    result, = host._execute_calls([_call()])

    assert host.tools.calls == []
    assert result.status == "cancelled" and result.error == "not started"


def test_unknown_result_stops_parallel_peer_before_output_is_bounded():
    bounding_result = threading.Event()
    peer_finished = threading.Event()
    checks = {"c1": 0, "c2": 0}

    class Policy(_FixedPolicy):
        def authorize(self, request):
            call = request.call
            checks[call.id] += 1
            if call.id == "c2" and checks[call.id] == 3:
                assert bounding_result.wait(3)
            return super().authorize(request)

    class Host(_Host):
        def _bound_tool_output(self, call, result):
            if call.id == "c1":
                bounding_result.set()
                assert peer_finished.wait(3)
            return super()._bound_tool_output(call, result)

        def _timed_execute_one(self, call, decision):
            result = super()._timed_execute_one(call, decision)
            if call.id == "c2":
                peer_finished.set()
            return result

    spec = ToolSpec("counter", effect=ToolEffect.WRITE, concurrent_safe=True)
    tools = _Tools(lambda call: ToolResult(
        call.id, call.name, "unconfirmed", side_effect_unknown=call.id == "c1"))
    host = Host(specs={spec.name: spec}, policy=Policy(), tools=tools, max_parallel=2)
    results = host._execute_calls([_call("c1", spec.name, {}), _call("c2", spec.name, {})])

    assert [call.id for call in tools.calls] == ["c1"]
    assert results[0].side_effect_unknown
    assert results[1].status == "cancelled" and results[1].error == "not started"


def test_unserializable_hook_context_fails_closed():
    host = _Host(hooks=_Hooks(lambda *_: ToolHookDecision(allow=True, context={"bad": {1}})))

    result, = host._execute_calls([_call()])

    assert result.status == "not_started"
    assert host.tools.calls == []
    assert any(kind == "tool_hook_error" for kind, _ in host.events)


def test_single_parallel_safe_call_is_timed():
    host = _Host()

    result, = host._execute_calls([_call()])

    assert result.status == "completed"
    assert result.call_id in host._tool_timings


def test_parallel_reads_overlap():
    def worker(call):
        time.sleep(0.05)
        return call.id

    host = _Host(tools=_Tools(worker), max_parallel=4)
    calls = [_call(f"c{i}", arguments={"path": f"p{i}"}) for i in range(4)]

    started = time.perf_counter()
    host._execute_calls(calls)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.15


def test_can_parallelize_is_cheap():
    spec = ToolSpec("t", read_only=True, parallel_safe=True, effect=ToolEffect.READ)
    started = time.perf_counter()
    for _ in range(200000):
        ToolExecutionMixin._can_parallelize(spec)
    assert time.perf_counter() - started < 1.0
