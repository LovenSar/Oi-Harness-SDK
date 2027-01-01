"""Unit tests for the validation helpers extracted from AgentRuntime.__init__.

Each helper is checked for legal values, illegal types, illegal ranges, and the
order in which conflicting inputs are rejected. Constructor-level tests confirm
that the helpers are wired in and that normalized values reach the instance.
"""
from __future__ import annotations

import pytest

from oi_core.budget import RequestAttemptBudget
from oi_core.context import OverflowRecovery
from oi_core.contracts import RunRequest
from oi_core.engine import runtime as runtime_mod
from oi_core.engine.runtime import (
    _build_request_budget,
    _check_run_request_identity,
    _check_run_request_limits,
    _micro_compact_token_threshold,
    _resolve_micro_compact_defaults,
    _resolve_overflow_recovery,
    _resolve_run_request,
    _validate_budget_and_model,
    _validate_budget_scalars,
    _validate_compact_thresholds,
    _validate_compact_tuning,
    _validate_event_batch_size,
    _validate_injectables,
    _validate_model_adapter,
    _validate_turn_and_deadline,
)
from oi_core.model_capabilities import ModelCapabilities


class _BareModel:
    def complete(self, _messages):
        raise AssertionError("constructor validation must not call the model")


class _FullModel(_BareModel):
    output_token_limit = 64

    def complete_with_context(self, _messages, _context):
        raise AssertionError("constructor validation must not call the model")

    @staticmethod
    def estimate_request_tokens(_messages, _max_output_tokens=0):
        return 1


class _NoEstimatorModel(_BareModel):
    output_token_limit = 64

    def complete_with_context(self, _messages, _context):
        raise AssertionError("constructor validation must not call the model")


class _NoOutputLimitModel(_FullModel):
    output_token_limit = None


class _Tools:
    def execute(self, _call):
        raise AssertionError("constructor validation must not execute tools")


def _expect(exc_type, message, call, *args, **kwargs):
    with pytest.raises(exc_type) as info:
        call(*args, **kwargs)
    assert str(info.value) == message


def _request(**overrides) -> RunRequest:
    base = dict(
        request_id="req-1",
        session_id="sess",
        operation="send",
        input_text="hello",
    )
    return RunRequest(**{**base, **overrides})


MESSAGES = ({"role": "user", "content": "hello"},)


def _identity(request=None, session_id="sess", start_input_id="req-1",
              messages=MESSAGES):
    _check_run_request_identity(
        request if request is not None else _request(),
        session_id, start_input_id, messages)


def _resolve(request, *, session_id="sess", start_input_id="req-1",
             messages=MESSAGES, max_turns=0, max_request_attempts=None,
             max_model_tokens=None, request_budget=None, deadline=None):
    return _resolve_run_request(
        request,
        session_id=session_id,
        start_input_id=start_input_id,
        start_messages=messages,
        max_turns=max_turns,
        max_request_attempts=max_request_attempts,
        max_model_tokens=max_model_tokens,
        request_budget=request_budget,
        deadline=deadline,
    )


# ---------------------------------------------------------------------------
# _check_run_request_identity
# ---------------------------------------------------------------------------

def test_run_request_identity_accepts_compatible_input():
    _identity()


def test_run_request_identity_accepts_without_optional_bindings():
    _check_run_request_identity(_request(), None, None, MESSAGES)


def test_run_request_identity_rejects_non_request():
    _expect(TypeError, "run_request must be a RunRequest or None",
            _identity, "not-a-request")


def test_run_request_identity_rejects_other_session():
    _expect(ValueError, "run request belongs to a different session",
            _identity, session_id="other")


def test_run_request_identity_rejects_steer_operation():
    _expect(ValueError, "only send requests can start an agent run",
            _identity, _request(operation="steer"))


def test_run_request_identity_rejects_start_input_mismatch():
    _expect(ValueError, "run request id does not match the active input id",
            _identity, start_input_id="other")


def test_run_request_identity_rejects_missing_input_text():
    messages = ({"role": "assistant", "content": "hello"},)
    _expect(ValueError, "run request text is missing from the active messages",
            _identity, messages=messages)


# ---------------------------------------------------------------------------
# _check_run_request_limits
# ---------------------------------------------------------------------------

def test_run_request_limits_accept_compatible_limits():
    _check_run_request_limits(_request(max_turns=4), 0, None, None, None, None)
    _check_run_request_limits(_request(max_turns=4), 4, None, None, None, None)


def test_run_request_limits_accept_matching_explicit_values():
    request = _request(max_request_attempts=2, max_model_tokens=30)
    _check_run_request_limits(request, 0, 2, 30, None, None)


def test_run_request_limits_reject_turn_conflict():
    _expect(ValueError, "max_turns conflicts with the run request budget",
            _check_run_request_limits, _request(max_turns=2), 3, None, None,
            None, None)


def test_run_request_limits_reject_attempt_conflict():
    _expect(ValueError,
            "request-attempt limit conflicts with the run request budget",
            _check_run_request_limits, _request(max_request_attempts=2), 0, 3,
            None, None, None)


def test_run_request_limits_reject_token_conflict():
    _expect(ValueError, "model-token limit conflicts with the run request budget",
            _check_run_request_limits, _request(max_model_tokens=20), 0, None,
            30, None, None)


def test_run_request_limits_reject_both_budget_forms():
    _expect(ValueError, "pass either run_request or request_budget, not both",
            _check_run_request_limits, _request(), 0, None, None,
            RequestAttemptBudget(2), None)


def test_run_request_limits_reject_deadline_conflict():
    request = _request(timeout_seconds=5.0)
    _expect(ValueError, "deadline conflicts with the run request timeout",
            _check_run_request_limits, request, 0, None, None, None, 1000.0)


# ---------------------------------------------------------------------------
# _resolve_run_request
# ---------------------------------------------------------------------------

def test_resolve_run_request_passes_through_without_request():
    assert _resolve(None, start_input_id="kept", max_turns=7,
                    max_request_attempts=3, max_model_tokens=9,
                    deadline=12.5) == (7, 3, 9, 12.5, "kept")


def test_resolve_run_request_adopts_request_budget_fields():
    request = _request(max_turns=4, max_request_attempts=2, max_model_tokens=30)
    assert _resolve(request) == (4, 2, 30, None, "req-1")


def test_resolve_run_request_derives_deadline_from_timeout(monkeypatch):
    monkeypatch.setattr(runtime_mod.time, "monotonic", lambda: 100.0)
    resolved = _resolve(_request(timeout_seconds=5.0))
    assert resolved == (0, None, None, 105.0, "req-1")


def test_resolve_run_request_checks_identity_before_limits():
    _expect(ValueError, "run request belongs to a different session",
            _resolve, _request(max_turns=2), session_id="other", max_turns=3)


# ---------------------------------------------------------------------------
# _validate_turn_and_deadline
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("max_turns,deadline", [
    (0, None), (5, 1000.0), (1, 0), (0, 1.5),
])
def test_turn_and_deadline_accept_valid_values(max_turns, deadline):
    _validate_turn_and_deadline(max_turns, deadline)


def test_turn_and_deadline_rejects_infinite_deadline():
    _expect(ValueError, "deadline must be a finite monotonic timestamp or None",
            _validate_turn_and_deadline, 0, float("inf"))


def test_turn_and_deadline_reject_negative_turns():
    _expect(ValueError, "max_turns cannot be negative",
            _validate_turn_and_deadline, -1, None)


@pytest.mark.parametrize("deadline", [
    "later", True, float("nan"), 10 ** 400,
])
def test_turn_and_deadline_reject_invalid_deadline(deadline):
    _expect(ValueError, "deadline must be a finite monotonic timestamp or None",
            _validate_turn_and_deadline, 0, deadline)


def test_turn_and_deadline_checks_turns_before_deadline():
    _expect(ValueError, "max_turns cannot be negative",
            _validate_turn_and_deadline, -1, "later")


# ---------------------------------------------------------------------------
# _validate_budget_scalars
# ---------------------------------------------------------------------------

def test_budget_scalars_accept_bounds():
    _validate_budget_scalars(
        max_request_attempts=0, max_model_tokens=0, context_window_tokens=1,
        compact_budget_tokens=1, auto_compact_ratio=1)
    _validate_budget_scalars(
        max_request_attempts=None, max_model_tokens=None,
        context_window_tokens=None, compact_budget_tokens=None,
        auto_compact_ratio=0.25)


@pytest.mark.parametrize("field,value,message", [
    ("max_request_attempts", -1,
     "max_request_attempts must be a non-negative integer or None"),
    ("max_request_attempts", True,
     "max_request_attempts must be a non-negative integer or None"),
    ("max_request_attempts", 1.5,
     "max_request_attempts must be a non-negative integer or None"),
    ("max_model_tokens", -1,
     "max_model_tokens must be a non-negative integer or None"),
    ("max_model_tokens", False,
     "max_model_tokens must be a non-negative integer or None"),
    ("context_window_tokens", 0,
     "context_window_tokens must be a positive integer or None"),
    ("context_window_tokens", True,
     "context_window_tokens must be a positive integer or None"),
    ("compact_budget_tokens", 0,
     "compact_budget_tokens must be a positive integer or None"),
    ("compact_budget_tokens", "10",
     "compact_budget_tokens must be a positive integer or None"),
    ("auto_compact_ratio", 0, "auto_compact_ratio must be within (0, 1]"),
    ("auto_compact_ratio", 1.5, "auto_compact_ratio must be within (0, 1]"),
    ("auto_compact_ratio", True, "auto_compact_ratio must be within (0, 1]"),
    ("auto_compact_ratio", "0.5", "auto_compact_ratio must be within (0, 1]"),
])
def test_budget_scalars_reject_invalid_value(field, value, message):
    kwargs = dict(max_request_attempts=None, max_model_tokens=None,
                  context_window_tokens=None, compact_budget_tokens=None,
                  auto_compact_ratio=0.5)
    kwargs[field] = value
    _expect(ValueError, message, _validate_budget_scalars, **kwargs)


def test_budget_scalars_check_attempts_before_tokens():
    _expect(ValueError,
            "max_request_attempts must be a non-negative integer or None",
            _validate_budget_scalars, max_request_attempts=-1,
            max_model_tokens=-1, context_window_tokens=None,
            compact_budget_tokens=None, auto_compact_ratio=0.5)


# ---------------------------------------------------------------------------
# _build_request_budget
# ---------------------------------------------------------------------------

def test_build_request_budget_returns_injected_instance():
    injected = RequestAttemptBudget(2)
    assert _build_request_budget(injected, None, None) is injected


def test_build_request_budget_builds_from_limits():
    budget = _build_request_budget(None, 3, 40)
    assert (budget.max_attempts, budget.max_tokens) == (3, 40)


def test_build_request_budget_rejects_wrong_type():
    _expect(TypeError, "request_budget must be a RequestAttemptBudget",
            _build_request_budget, object(), None, None)


def test_build_request_budget_rejects_mixed_forms():
    _expect(ValueError,
            "pass either request_budget or individual budget limits, not both",
            _build_request_budget, RequestAttemptBudget(2), 2, None)


# ---------------------------------------------------------------------------
# _validate_model_adapter
# ---------------------------------------------------------------------------

def test_model_adapter_accepts_unbounded_bare_model():
    _validate_model_adapter(_BareModel(), RequestAttemptBudget(), None, None)


def test_model_adapter_accepts_full_model_for_all_gates():
    _validate_model_adapter(
        _FullModel(), RequestAttemptBudget(2, 10), 100, 1000.0)


@pytest.mark.parametrize("budget,window,deadline", [
    (RequestAttemptBudget(2), None, None),
    (RequestAttemptBudget(None, 10), None, None),
    (RequestAttemptBudget(), 100, None),
    (RequestAttemptBudget(), None, 1000.0),
])
def test_model_adapter_requires_context_aware_model(budget, window, deadline):
    _expect(ValueError,
            "model budgets, context windows, and deadlines require a "
            "context-aware model adapter",
            _validate_model_adapter, _BareModel(), budget, window, deadline)


def test_model_adapter_requires_estimator_for_token_limits():
    _expect(ValueError, "model token limits require a request token estimator",
            _validate_model_adapter, _NoEstimatorModel(),
            RequestAttemptBudget(None, 10), None, None)


def test_model_adapter_requires_positive_output_limit():
    _expect(ValueError,
            "context windows require the model adapter to expose a positive "
            "output_token_limit",
            _validate_model_adapter, _NoOutputLimitModel(),
            RequestAttemptBudget(), 100, None)


# ---------------------------------------------------------------------------
# _validate_budget_and_model
# ---------------------------------------------------------------------------

def _budget_and_model(model=None, **overrides):
    kwargs = dict(
        max_turns=0,
        max_request_attempts=None,
        max_model_tokens=None,
        context_window_tokens=None,
        compact_budget_tokens=None,
        request_budget=None,
        auto_compact_ratio=0.5,
        deadline=None,
    )
    kwargs.update(overrides)
    return _validate_budget_and_model(
        model if model is not None else _BareModel(), **kwargs)


def test_budget_and_model_returns_effective_budget():
    budget = _budget_and_model(max_request_attempts=2, max_model_tokens=30,
                               model=_FullModel())
    assert (budget.max_attempts, budget.max_tokens) == (2, 30)


def test_budget_and_model_checks_turns_before_budget_scalars():
    _expect(ValueError, "max_turns cannot be negative",
            _budget_and_model, max_turns=-1, max_request_attempts=-1)


def test_budget_and_model_checks_scalars_before_request_budget_type():
    _expect(ValueError,
            "max_request_attempts must be a non-negative integer or None",
            _budget_and_model, max_request_attempts=-1, request_budget=object())


def test_budget_and_model_checks_request_budget_before_model_gate():
    _expect(TypeError, "request_budget must be a RequestAttemptBudget",
            _budget_and_model, request_budget=object(), deadline=1.0)


def test_budget_and_model_checks_context_window_before_model_gate():
    _expect(ValueError,
            "model budgets, context windows, and deadlines require a "
            "context-aware model adapter",
            _budget_and_model, context_window_tokens=100)


# ---------------------------------------------------------------------------
# _resolve_micro_compact_defaults
# ---------------------------------------------------------------------------

def test_micro_compact_defaults_use_module_defaults(monkeypatch):
    for name in ("OI_MICRO_COMPACT_MIN_CHARS",
                 "OI_MICRO_COMPACT_KEEP_RECENT",
                 "OI_MICRO_COMPACT_IDLE_SECS"):
        monkeypatch.delenv(name, raising=False)
    assert _resolve_micro_compact_defaults(None, None, None) == (200_000, 8, 300)


def test_micro_compact_defaults_read_environment(monkeypatch):
    monkeypatch.setenv("OI_MICRO_COMPACT_MIN_CHARS", "11")
    monkeypatch.setenv("OI_MICRO_COMPACT_KEEP_RECENT", "12")
    monkeypatch.setenv("OI_MICRO_COMPACT_IDLE_SECS", "13")
    assert _resolve_micro_compact_defaults(None, None, None) == (11, 12, 13)


def test_micro_compact_defaults_explicit_values_win(monkeypatch):
    monkeypatch.setenv("OI_MICRO_COMPACT_MIN_CHARS", "11")
    assert _resolve_micro_compact_defaults(7, 8, 9) == (7, 8, 9)


def test_micro_compact_defaults_blank_environment_falls_back(monkeypatch):
    monkeypatch.setenv("OI_MICRO_COMPACT_MIN_CHARS", "  ")
    assert _resolve_micro_compact_defaults(None, 8, 300) == (200_000, 8, 300)


# ---------------------------------------------------------------------------
# _validate_compact_thresholds
# ---------------------------------------------------------------------------

def _thresholds(**overrides):
    kwargs = dict(
        micro_compact_min_chars=1,
        micro_compact_keep_recent=1,
        micro_compact_idle_secs=1,
        micro_compact_window_ratio=None,
        max_output_continuations=0,
        compact_keep_recent_tokens=None,
        compact_keep_min_tokens=1,
    )
    kwargs.update(overrides)
    return _validate_compact_thresholds(**kwargs)


def test_compact_thresholds_accept_bounds():
    _thresholds()
    _thresholds(micro_compact_window_ratio=1, compact_keep_recent_tokens=1)


@pytest.mark.parametrize("field,value,message", [
    ("micro_compact_min_chars", 0,
     "micro_compact_min_chars must be a positive integer"),
    ("micro_compact_min_chars", True,
     "micro_compact_min_chars must be a positive integer"),
    ("micro_compact_keep_recent", -1,
     "micro_compact_keep_recent must be a positive integer"),
    ("micro_compact_idle_secs", "5",
     "micro_compact_idle_secs must be a positive integer"),
    ("micro_compact_window_ratio", 0,
     "micro_compact_window_ratio must be within (0, 1] or None"),
    ("micro_compact_window_ratio", 1.5,
     "micro_compact_window_ratio must be within (0, 1] or None"),
    ("micro_compact_window_ratio", True,
     "micro_compact_window_ratio must be within (0, 1] or None"),
    ("max_output_continuations", -1,
     "max_output_continuations must be a non-negative integer"),
    ("max_output_continuations", False,
     "max_output_continuations must be a non-negative integer"),
    ("compact_keep_recent_tokens", 0,
     "compact_keep_recent_tokens must be a positive integer or None"),
    ("compact_keep_recent_tokens", True,
     "compact_keep_recent_tokens must be a positive integer or None"),
    ("compact_keep_min_tokens", 0,
     "compact_keep_min_tokens must be a positive integer"),
    ("compact_keep_min_tokens", False,
     "compact_keep_min_tokens must be a positive integer"),
])
def test_compact_thresholds_reject_invalid_value(field, value, message):
    _expect(ValueError, message, _thresholds, **{field: value})


def test_compact_thresholds_check_min_chars_group_first():
    _expect(ValueError, "micro_compact_min_chars must be a positive integer",
            _thresholds, micro_compact_min_chars=0,
            micro_compact_window_ratio=2, compact_keep_min_tokens=0)


# ---------------------------------------------------------------------------
# _validate_compact_tuning
# ---------------------------------------------------------------------------

def _tuning(**overrides):
    kwargs = dict(
        micro_compact_min_chars=1,
        micro_compact_keep_recent=2,
        micro_compact_idle_secs=3,
        micro_compact_window_ratio=None,
        max_output_continuations=2,
        compact_keep_recent_tokens=None,
        compact_keep_min_tokens=1,
        micro_compact_tool_allowlist=None,
        micro_compact_min_saved_tokens=0,
        auto_compact_max_consecutive_failures=1,
    )
    kwargs.update(overrides)
    return _validate_compact_tuning(**kwargs)


def test_compact_tuning_returns_normalized_values():
    assert _tuning() == (1, 2, 3)
    assert _tuning(micro_compact_tool_allowlist=["read", "write"]) == (1, 2, 3)


def test_compact_tuning_normalizes_environment_defaults(monkeypatch):
    monkeypatch.delenv("OI_MICRO_COMPACT_MIN_CHARS", raising=False)
    monkeypatch.delenv("OI_MICRO_COMPACT_KEEP_RECENT", raising=False)
    monkeypatch.delenv("OI_MICRO_COMPACT_IDLE_SECS", raising=False)
    assert _tuning(micro_compact_min_chars=None, micro_compact_keep_recent=None,
                   micro_compact_idle_secs=None) == (200_000, 8, 300)


def test_compact_tuning_rejects_string_allowlist():
    _expect(TypeError,
            "micro_compact_tool_allowlist must be a Sequence[str] or None",
            _tuning, micro_compact_tool_allowlist="read_file")


def test_compact_tuning_rejects_non_string_allowlist_entry():
    _expect(TypeError, "micro_compact_tool_allowlist entries must be strings",
            _tuning, micro_compact_tool_allowlist=["read_file", 1])


@pytest.mark.parametrize("value,message", [
    (-1, "micro_compact_min_saved_tokens must be a non-negative integer"),
    (True, "micro_compact_min_saved_tokens must be a non-negative integer"),
    (0, None),
])
def test_compact_tuning_validates_min_saved_tokens(value, message):
    if message is None:
        assert _tuning(micro_compact_min_saved_tokens=value) == (1, 2, 3)
    else:
        _expect(ValueError, message, _tuning, micro_compact_min_saved_tokens=value)


@pytest.mark.parametrize("value", [0, -1, True])
def test_compact_tuning_rejects_invalid_failure_threshold(value):
    _expect(ValueError,
            "auto_compact_max_consecutive_failures must be a positive integer",
            _tuning, auto_compact_max_consecutive_failures=value)


def test_compact_tuning_checks_allowlist_before_min_saved():
    _expect(TypeError,
            "micro_compact_tool_allowlist must be a Sequence[str] or None",
            _tuning, micro_compact_tool_allowlist="read",
            micro_compact_min_saved_tokens=-1)


def test_compact_tuning_checks_thresholds_before_allowlist():
    _expect(ValueError, "micro_compact_min_chars must be a positive integer",
            _tuning, micro_compact_min_chars=0,
            micro_compact_tool_allowlist="read")


# ---------------------------------------------------------------------------
# _validate_injectables
# ---------------------------------------------------------------------------

def test_injectables_accept_none_and_callables():
    _validate_injectables(None, None, None, None, None)
    _validate_injectables(ModelCapabilities(), lambda: "id",
                          lambda *a, **k: None, lambda *a, **k: None,
                          lambda *a, **k: None)


def test_injectables_reject_bad_model_capabilities():
    _expect(TypeError, "model_capabilities must be a ModelCapabilities or None",
            _validate_injectables, "caps", None, None, None, None)


@pytest.mark.parametrize("index,name", [
    (1, "uuid_factory"), (2, "micro_compact"),
    (3, "auto_compact"), (4, "compact_to_fit"),
])
def test_injectables_reject_non_callable(index, name):
    args = [None, None, None, None, None]
    args[index] = 3
    _expect(TypeError, f"{name} must be callable or None",
            _validate_injectables, *args)


def test_injectables_check_model_capabilities_first():
    _expect(TypeError, "model_capabilities must be a ModelCapabilities or None",
            _validate_injectables, "caps", 3, None, None, None)


# ---------------------------------------------------------------------------
# _micro_compact_token_threshold
# ---------------------------------------------------------------------------

def test_micro_compact_threshold_requires_both_inputs():
    assert _micro_compact_token_threshold(None, 0.5) is None
    assert _micro_compact_token_threshold(100, None) is None
    assert _micro_compact_token_threshold(None, None) is None


def test_micro_compact_threshold_uses_window_ratio():
    assert _micro_compact_token_threshold(100, 0.5) == 50
    assert _micro_compact_token_threshold(100, 1) == 100


# ---------------------------------------------------------------------------
# _resolve_overflow_recovery
# ---------------------------------------------------------------------------

def test_overflow_recovery_defaults_to_fresh_instance():
    assert isinstance(_resolve_overflow_recovery(None), OverflowRecovery)


def test_overflow_recovery_passes_injected_instance():
    injected = OverflowRecovery()
    assert _resolve_overflow_recovery(injected) is injected


def test_overflow_recovery_rejects_wrong_type():
    _expect(TypeError, "overflow_recovery must be an OverflowRecovery or None",
            _resolve_overflow_recovery, "recover")


# ---------------------------------------------------------------------------
# _validate_event_batch_size
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [1, 2, 100])
def test_event_batch_size_accepts_positive_int(value):
    _validate_event_batch_size(value)


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "2"])
def test_event_batch_size_rejects_invalid_value(value):
    _expect(ValueError, "event_batch_size must be a positive integer",
            _validate_event_batch_size, value)


# ---------------------------------------------------------------------------
# constructor wiring and normalization
# ---------------------------------------------------------------------------

def _runtime(**overrides):
    kwargs = dict(model=_BareModel(), tools=_Tools(), messages=[])
    kwargs.update(overrides)
    return runtime_mod.AgentRuntime(**kwargs)


def test_constructor_minimum_context_output_tokens_defaults_to_none_and_accepts_positive_int():
    assert _runtime().minimum_context_output_tokens is None
    assert _runtime(minimum_context_output_tokens=8).minimum_context_output_tokens == 8


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "8"])
def test_constructor_rejects_invalid_minimum_context_output_tokens(value):
    _expect(
        ValueError,
        "minimum_context_output_tokens must be a positive integer or None",
        _runtime,
        minimum_context_output_tokens=value,
    )


def test_constructor_assigns_normalized_compact_values(monkeypatch):
    monkeypatch.setenv("OI_MICRO_COMPACT_KEEP_RECENT", "6")
    runtime = _runtime(model=_FullModel(),
                       micro_compact_min_chars=5,
                       micro_compact_tool_allowlist=["read", "write"],
                       context_window_tokens=100,
                       micro_compact_window_ratio=0.5)
    assert runtime._micro_compact_min_chars == 5
    assert runtime._micro_compact_keep_recent == 6
    assert runtime._micro_compact_idle_secs == 300
    assert runtime._micro_compact_tool_allowlist == ("read", "write")
    assert runtime._micro_compact_min_tokens == 50


def test_constructor_keeps_allowlist_none():
    assert _runtime()._micro_compact_tool_allowlist is None


def test_constructor_adopts_run_request_values(monkeypatch):
    monkeypatch.setattr(runtime_mod.time, "monotonic", lambda: 10.0)
    request = _request(max_turns=4, max_request_attempts=2, max_model_tokens=30,
                       timeout_seconds=5.0)
    runtime = _runtime(
        model=_FullModel(),
        messages=[{"role": "user", "content": "hello"}],
        session_id="sess",
        start_messages=[{"role": "user", "content": "hello"}],
        run_request=request,
    )
    assert runtime.max_turns == 4
    assert runtime.request_budget.max_attempts == 2
    assert runtime.request_budget.max_tokens == 30
    assert runtime.deadline == 15.0
    assert runtime.start_input_id == "req-1"
    assert runtime.session_id == "sess"
    assert runtime.run_request is request


def test_constructor_checks_task_id_before_run_request():
    _expect(TypeError, "task_id must be a string", _runtime,
            task_id=1, run_request="bad")


def test_constructor_checks_capabilities_before_run_request():
    _expect(TypeError, "capabilities must be a DomainCapabilities or None",
            _runtime, capabilities="bad", run_request="bad")


def test_constructor_checks_run_request_before_compact_tuning():
    _expect(ValueError, "run request belongs to a different session", _runtime,
            run_request=_request(), session_id="other",
            micro_compact_min_chars=0)


def test_constructor_checks_model_gate_before_overflow():
    _expect(ValueError,
            "model budgets, context windows, and deadlines require a "
            "context-aware model adapter",
            _runtime, context_window_tokens=100, overflow_recovery="bad")


def test_constructor_checks_overflow_before_event_batch():
    _expect(TypeError, "overflow_recovery must be an OverflowRecovery or None",
            _runtime, overflow_recovery="bad", event_batch_size=0)


def test_champion_agent_forwards_env_before_runtime_init():
    import json as _json
    import os as _os
    import subprocess as _subprocess
    import sys as _sys
    from pathlib import Path as _Path

    repo_root = str(_Path(__file__).resolve().parents[3])
    env = dict(_os.environ)
    env["PYTHONPATH"] = _os.pathsep.join(filter(None, (
        str(_Path(repo_root) / "harness" / "src"), env.get("PYTHONPATH", ""))))
    # Ignore repository-local .env so it cannot pre-fill OI_* before forwarding.
    env["CTF_ROUTER_MANAGED_SUBMISSION"] = "1"
    env.update({
        "CHAMPION_CONTEXT_WINDOW_WARNING_RATIO": "0.42",
        "CHAMPION_MICRO_COMPACT_MIN_CHARS": "1234",
        "CHAMPION_MICRO_COMPACT_KEEP_RECENT": "99",
        "CHAMPION_MICRO_COMPACT_IDLE_SECS": "5",
    })
    env.pop("OI_CONTEXT_WINDOW_WARNING_RATIO", None)
    env.pop("OI_MICRO_COMPACT_MIN_CHARS", None)
    env.pop("OI_MICRO_COMPACT_KEEP_RECENT", None)
    env.pop("OI_MICRO_COMPACT_IDLE_SECS", None)
    env.pop("OI_LEGACY_APP_DIR", None)

    code = (
        "import json, os; "
        "from adapters.ctf import champion_agent; "
        "import oi_core.context._core as cc, oi_core.engine.runtime as rt; "
        "print(json.dumps({"
        "'ratio': cc.CONTEXT_WINDOW_WARNING_RATIO, "
        "'mc': list(rt._resolve_micro_compact_defaults(None, None, None)), "
        "'legacy': os.environ.get('OI_LEGACY_APP_DIR')"
        "}))"
    )
    proc = _subprocess.run(
        [_sys.executable, "-c", code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    data = _json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["ratio"] == 0.42
    assert data["mc"] == [1234, 99, 5]
    assert data["legacy"] == "TPCTF-Agent"
