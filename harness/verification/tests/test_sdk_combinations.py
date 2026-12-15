"""Combination matrix for the SDK's external input contracts.

These tests cover field combinations instead of one happy path.  Every row
states the rule it exercises, and every rejection pins the exact message, so
reordering the source validation breaks a test.  Only frozen dataclasses and
in-memory objects are built here.  No SQLite, no subprocesses, no file I/O.
"""
from __future__ import annotations

import itertools
from types import MappingProxyType, SimpleNamespace

import pytest

from oi_core.adapter_contract import validate_adapter
from oi_core.contracts import DomainOutcome, ProtocolError
from oi_core.task_driver import TaskAdapter, TurnDecision
from oi_core.tasks.protocol import (
    CANONICAL_OUTCOMES,
    SubtaskGrant,
    SubtaskLimits,
    SubtaskReceipt,
    SubtaskUsage,
)


def _expect_error(exc_type, expected, call, why):
    """Assert that ``call`` raises ``exc_type`` with the exact stable message."""
    try:
        call()
    except exc_type as exc:
        assert str(exc) == expected, f"unstable message for {why}: {exc}"
    else:
        pytest.fail(f"expected {exc_type.__name__}({expected!r}) but call succeeded: {why}")


def _expect_ok(call, why):
    """Assert that ``call`` succeeds and return its value."""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - the failure context is the point
        pytest.fail(f"expected acceptance but got {type(exc).__name__}: {exc} ({why})")


def _raiser(exc):
    """Return a zero-argument callable that raises ``exc``."""
    def _raise():
        raise exc
    return _raise


# ---------------------------------------------------------------------------
# a. SubtaskLimits: five fields x representative values, product-sampled.
# ---------------------------------------------------------------------------

_LIMIT_FIELD_ORDER = (
    "max_attempts",
    "max_model_tokens",
    "max_turns",
    "max_seconds",
    "deadline_epoch",
)

# (label, value, expected error).  The expected error is the exact message the
# source raises when only this field holds the value; None means accepted.
_LIMIT_CASES = {
    "max_attempts": (
        ("none", None, None),
        ("zero", 0, None),
        ("one", 1, None),
        ("huge", 10**9, None),
        ("negative", -1, "max_attempts must be non-negative"),
        ("true", True, "max_attempts must be an integer"),
        ("false", False, "max_attempts must be an integer"),
        ("float", 1.0, "max_attempts must be an integer"),
        ("str", "10", "max_attempts must be an integer"),
    ),
    "max_model_tokens": (
        ("none", None, None),
        ("zero", 0, None),
        ("one", 1, None),
        ("huge", 10**9, None),
        ("negative", -1, "max_model_tokens must be non-negative"),
        ("true", True, "max_model_tokens must be an integer"),
        ("false", False, "max_model_tokens must be an integer"),
        ("float", 1.0, "max_model_tokens must be an integer"),
        ("str", "10", "max_model_tokens must be an integer"),
    ),
    "max_turns": (
        ("none", None, None),
        ("zero", 0, "max_turns must be greater than zero"),
        ("one", 1, None),
        ("huge", 10**9, None),
        ("negative", -1, "max_turns must be greater than zero"),
        ("true", True, "max_turns must be an integer"),
        ("false", False, "max_turns must be an integer"),
        ("float", 2.0, "max_turns must be an integer"),
        ("str", "6", "max_turns must be an integer"),
    ),
    "max_seconds": (
        ("none", None, None),
        ("zero", 0, "max_seconds must be greater than zero"),
        ("one", 1, None),
        ("huge", 10**9, None),
        ("negative", -1, "max_seconds must be greater than zero"),
        ("true", True, "max_seconds must be an integer"),
        ("false", False, "max_seconds must be an integer"),
        ("float", 2.0, "max_seconds must be an integer"),
        ("str", "60", "max_seconds must be an integer"),
    ),
    "deadline_epoch": (
        ("none", None, None),
        ("int_zero", 0, None),
        ("int_epoch", 1730000000, None),
        ("float_epoch", 1730000000.5, None),
        ("inf", float("inf"), None),
        ("negative_int", -1, "deadline_epoch must be non-negative"),
        ("negative_float", -0.5, "deadline_epoch must be non-negative"),
        ("nan", float("nan"), "deadline_epoch must be non-negative"),
        ("true", True, "deadline_epoch must be a number"),
        ("false", False, "deadline_epoch must be a number"),
        ("str", "now", "deadline_epoch must be a number"),
    ),
}

_LIMIT_VALUE_CASES = [
    (
        f"{field}:{label}",
        field,
        value,
        expected,
        "accepted: the value satisfies the per-field rule"
        if expected is None
        else "rejected: the first violated rule fixes the message",
    )
    for field, cases in _LIMIT_CASES.items()
    for label, value, expected in cases
]

# Four representatives per field give 4**5 = 1024 rows.  The legal ones are the
# all-accepted rows: two legal representatives per field, 2**5 = 32 rows.
_LIMIT_PRODUCT_LABELS = {
    "max_attempts": ("none", "zero", "negative", "true"),
    "max_model_tokens": ("none", "huge", "negative", "str"),
    "max_turns": ("none", "one", "zero", "true"),
    "max_seconds": ("none", "huge", "negative", "float"),
    "deadline_epoch": ("none", "int_zero", "negative_int", "str"),
}
_LIMIT_PRODUCT = list(itertools.product(
    *(_LIMIT_PRODUCT_LABELS[field] for field in _LIMIT_FIELD_ORDER)))


def _limit_entry(field, label):
    for case_label, value, error in _LIMIT_CASES[field]:
        if case_label == label:
            return value, error
    raise KeyError(f"unknown limit case {field}:{label}")


def _limit_row(labels_by_field):
    """Expand one product row and find the first field the source rejects."""
    values = {}
    expected = None
    culprit = None
    for field in _LIMIT_FIELD_ORDER:
        value, error = _limit_entry(field, labels_by_field[field])
        values[field] = value
        if expected is None and error is not None:
            expected, culprit = error, field
    return values, expected, culprit


def _limit_why(labels_by_field, culprit):
    if culprit is None:
        return f"{labels_by_field}: every field accepts its representative"
    return (f"{labels_by_field}: first invalid field is {culprit}; "
            "later invalid fields are never reached")


@pytest.mark.parametrize(
    "label,field,value,expected,why", _LIMIT_VALUE_CASES,
    ids=[case[0] for case in _LIMIT_VALUE_CASES])
def test_limit_single_field_matrix(label, field, value, expected, why):
    if expected is None:
        # The value satisfies this field's own rule, so construction must succeed.
        limits = _expect_ok(lambda: SubtaskLimits(**{field: value}), why)
        if field == "deadline_epoch" and value is not None:
            # __post_init__ coerces any numeric deadline to float.
            assert type(limits.deadline_epoch) is float
            assert limits.deadline_epoch == float(value)
        else:
            assert getattr(limits, field) == value
        # from_dict delegates to the constructor, so it must reach the same state.
        assert SubtaskLimits.from_dict({field: value}).to_dict() == limits.to_dict()
    else:
        _expect_error(ValueError, expected,
                      lambda: SubtaskLimits(**{field: value}), why)
        # from_dict reads with data.get and delegates, so the message is unchanged.
        _expect_error(ValueError, expected,
                      lambda: SubtaskLimits.from_dict({field: value}), why)


def test_limit_product_accepts_exactly_the_legal_rows():
    accepted = 0
    for combo in _LIMIT_PRODUCT:
        labels = dict(zip(_LIMIT_FIELD_ORDER, combo))
        values, expected, culprit = _limit_row(labels)
        if expected is None:
            # All five fields satisfy their rule, so the whole row must construct.
            limits = _expect_ok(lambda: SubtaskLimits(**values),
                                _limit_why(labels, culprit))
            for field in _LIMIT_FIELD_ORDER:
                if field == "deadline_epoch" and values[field] is not None:
                    assert type(limits.deadline_epoch) is float
                    assert limits.deadline_epoch == float(values[field])
                else:
                    assert getattr(limits, field) == values[field]
            accepted += 1
        else:
            # Only the earliest violating field supplies a message.
            _expect_error(ValueError, expected,
                          lambda: SubtaskLimits(**values),
                          _limit_why(labels, culprit))
    # Exactly the two legal representatives per field can all hold at once.
    assert accepted == 2 ** 5


def test_limit_product_from_dict_agrees_with_constructor():
    for combo in _LIMIT_PRODUCT:
        labels = dict(zip(_LIMIT_FIELD_ORDER, combo))
        values, expected, culprit = _limit_row(labels)
        if expected is None:
            # The mapping path carries the same accepted values into the constructor.
            assert SubtaskLimits.from_dict(values) == SubtaskLimits(**values)
        else:
            # The mapping path preserves the first-field error and its message.
            _expect_error(ValueError, expected,
                          lambda: SubtaskLimits.from_dict(values),
                          _limit_why(labels, culprit))


@pytest.mark.parametrize("payload", ["x", ["x"], 1, (), None],
                         ids=["str", "list", "int", "tuple", "none"])
def test_limit_from_dict_requires_a_mapping(payload):
    # _object rejects every non-Mapping payload, including None; the leniency of
    # _as_limits(None) only applies when limits is a nested field.
    _expect_error(ValueError, "SubtaskLimits must be a JSON object",
                  lambda: SubtaskLimits.from_dict(payload), repr(payload))


def test_limit_from_dict_ignores_unknown_fields():
    # Unknown input keys are dropped rather than rejected.
    limits = SubtaskLimits.from_dict({"max_attempts": 2, "future_limit": 9})
    assert limits.max_attempts == 2
    # The wire output returns exactly the five known fields.
    assert set(limits.to_dict()) == set(_LIMIT_FIELD_ORDER)


# ---------------------------------------------------------------------------
# b. SubtaskGrant: missing fields, type errors, empty strings, overlong IDs.
# ---------------------------------------------------------------------------

_GRANT_REQUIRED = ("contract_version", "child_id", "parent_id", "depth", "limits")
_GRANT_MISSING = [
    subset
    for size in range(len(_GRANT_REQUIRED) + 1)
    for subset in itertools.combinations(_GRANT_REQUIRED, size)
]


def _grant_payload(**overrides):
    payload = {
        "contract_version": 1,
        "child_id": "child-1",
        "parent_id": "parent-1",
        "depth": 1,
        "limits": {"max_attempts": 3, "max_turns": 6},
    }
    payload.update(overrides)
    return payload


def _grant(**overrides):
    fields = {
        "contract_version": 1,
        "child_id": "child-1",
        "parent_id": "parent-1",
        "depth": 1,
        "limits": SubtaskLimits(max_attempts=3, max_turns=6),
    }
    fields.update(overrides)
    return SubtaskGrant(**fields)


@pytest.mark.parametrize(
    "missing", _GRANT_MISSING,
    ids=["none" if not subset else "+".join(subset) for subset in _GRANT_MISSING])
def test_grant_missing_required_field_subsets(missing):
    payload = _grant_payload()
    for field in missing:
        del payload[field]
    if not missing:
        # Complete payloads parse; this anchors the empty-subset row.
        assert SubtaskGrant.from_dict(payload).child_id == "child-1"
        return
    # _required runs in declaration order, so only the earliest missing field is named.
    first = next(field for field in _GRANT_REQUIRED if field in missing)
    _expect_error(ValueError, f"missing required field: {first}",
                  lambda: SubtaskGrant.from_dict(payload),
                  f"missing subset {missing}")


_CONTRACT_VERSION_CASES = (
    ("one", 1, None, "1 is the only version the wire contract accepts"),
    ("two", 2, "contract_version must be 1", "another integer version is rejected"),
    ("zero", 0, "contract_version must be 1", "0 is not the current version"),
    ("negative", -1, "contract_version must be 1", "negative versions are rejected"),
    ("true", True, "contract_version must be 1",
     "bool fails the exact type(value) is int check"),
    ("float", 1.0, "contract_version must be 1", "float 1.0 is not the integer 1"),
    ("str", "1", "contract_version must be 1", "string digits are not an integer"),
    ("none", None, "contract_version must be 1", "None cannot name a version"),
)

_GRANT_CTOR_CASES = (
    [
        (f"version-{label}", "contract_version", value, expected, why)
        for label, value, expected, why in _CONTRACT_VERSION_CASES
    ] + [
        ("child-ok", "child_id", "child-1", None,
         "non-empty text names the child"),
        ("child-padded", "child_id", " child-1 ", None,
         "only strip() for emptiness is applied; the stored value keeps padding"),
        ("child-overlong", "child_id", "c" * 10_000, None,
         "the ID rule has no upper bound, unlike DomainOutcome tokens"),
        ("child-empty", "child_id", "", "child_id must be a non-empty string",
         "empty text is not an identifier"),
        ("child-blank", "child_id", "   ", "child_id must be a non-empty string",
         "whitespace-only text strips to empty"),
        ("child-none", "child_id", None, "child_id must be a non-empty string",
         "None is not text"),
        ("child-int", "child_id", 7, "child_id must be a non-empty string",
         "integers are not text"),
        ("child-bytes", "child_id", b"child", "child_id must be a non-empty string",
         "bytes are not str"),
        ("parent-ok", "parent_id", "parent-1", None,
         "non-empty text names the parent"),
        ("parent-empty", "parent_id", "", "parent_id must be a non-empty string",
         "the parent ID follows the same rule"),
        ("parent-blank", "parent_id", "   ", "parent_id must be a non-empty string",
         "whitespace-only text is rejected"),
        ("parent-none", "parent_id", None, "parent_id must be a non-empty string",
         "None is not text"),
        ("parent-int", "parent_id", 9, "parent_id must be a non-empty string",
         "integers are not text"),
        ("depth-zero", "depth", 0, None,
         "non-negative is the only rule, so depth 0 is legal"),
        ("depth-huge", "depth", 10**9, None, "there is no upper bound on depth"),
        ("depth-negative", "depth", -1, "depth must be non-negative",
         "negative depth is rejected"),
        ("depth-none", "depth", None, "depth is required",
         "allow_none=False turns None into a required-field error"),
        ("depth-true", "depth", True, "depth must be an integer",
         "bool fails the exact integer check"),
        ("depth-float", "depth", 1.0, "depth must be an integer",
         "float is not an integer"),
        ("depth-str", "depth", "1", "depth must be an integer",
         "string digits are not an integer"),
        ("limits-ok", "limits", SubtaskLimits(), None,
         "an empty limits object is still a SubtaskLimits instance"),
        ("limits-none", "limits", None, "limits must be a SubtaskLimits instance",
         "the constructor does not coerce None"),
        ("limits-dict", "limits", {}, "limits must be a SubtaskLimits instance",
         "mapping coercion exists only in from_dict"),
        ("limits-str", "limits", "unbounded", "limits must be a SubtaskLimits instance",
         "strings are not limits"),
    ]
)


@pytest.mark.parametrize(
    "label,field,value,expected,why", _GRANT_CTOR_CASES,
    ids=[case[0] for case in _GRANT_CTOR_CASES])
def test_grant_constructor_field_matrix(label, field, value, expected, why):
    if expected is None:
        # The field value satisfies its own rule, so the whole grant is legal.
        grant = _expect_ok(lambda: _grant(**{field: value}), why)
        assert getattr(grant, field) == value
    else:
        # The overridden field is the only invalid one, so its message appears.
        _expect_error(ValueError, expected, lambda: _grant(**{field: value}), why)


_GRANT_FROM_DICT_CASES = (
    ("limits-object", {"limits": {}}, None,
     "a mapping is converted into SubtaskLimits"),
    ("limits-partial", {"limits": {"max_turns": 6}}, None,
     "missing limit keys default to None"),
    ("limits-none", {"limits": None}, "limits must be a SubtaskLimits instance",
     "_as_limits passes None through and the constructor rejects it"),
    ("limits-str", {"limits": "unbounded"}, "limits must be an object or null",
     "_as_limits rejects non-mapping non-None values"),
    ("limits-list", {"limits": []}, "limits must be an object or null",
     "a list is not a mapping"),
    ("limits-zero-turns", {"limits": {"max_turns": 0}},
     "max_turns must be greater than zero",
     "nested limits go through the constructor and keep its messages"),
    ("limits-negative-attempts", {"limits": {"max_attempts": -1}},
     "max_attempts must be non-negative",
     "nested negative counters are rejected"),
    ("limits-float-tokens", {"limits": {"max_model_tokens": 1.5}},
     "max_model_tokens must be an integer",
     "nested non-integers are rejected"),
)


@pytest.mark.parametrize(
    "label,overrides,expected,why", _GRANT_FROM_DICT_CASES,
    ids=[case[0] for case in _GRANT_FROM_DICT_CASES])
def test_grant_from_dict_limits_matrix(label, overrides, expected, why):
    if expected is None:
        # The mapping is a legal limits object after conversion.
        grant = _expect_ok(
            lambda: SubtaskGrant.from_dict(_grant_payload(**overrides)), why)
        assert isinstance(grant.limits, SubtaskLimits)
    else:
        _expect_error(ValueError, expected,
                      lambda: SubtaskGrant.from_dict(_grant_payload(**overrides)),
                      why)


_GRANT_FIELD_STATES = {
    "contract_version": (("ok", 1, None),
                         ("bad", 2, "contract_version must be 1")),
    "child_id": (("ok", "child-1", None),
                 ("bad", "", "child_id must be a non-empty string")),
    "parent_id": (("ok", "parent-1", None),
                  ("bad", None, "parent_id must be a non-empty string")),
    "depth": (("ok", 0, None),
              ("bad", -1, "depth must be non-negative")),
    "limits": (("ok", SubtaskLimits(), None),
               ("bad", None, "limits must be a SubtaskLimits instance")),
}
_GRANT_STATE_ROWS = list(itertools.product(
    *(_GRANT_FIELD_STATES[field] for field in _GRANT_REQUIRED)))


def test_grant_constructor_reports_only_the_first_invalid_field():
    for row in _GRANT_STATE_ROWS:
        values = {}
        expected = None
        culprit = None
        for field, (state, value, error) in zip(_GRANT_REQUIRED, row):
            values[field] = value
            if expected is None and error is not None:
                expected, culprit = error, field
        if expected is None:
            # depth 0 and an empty limits object are legal, so the all-ok row builds.
            _expect_ok(lambda: SubtaskGrant(**values), row)
        else:
            # __post_init__ checks in declaration order and stops at the first failure.
            _expect_error(ValueError, expected, lambda: SubtaskGrant(**values),
                          f"{row}: first invalid field is {culprit}")
    # Two states per field over five fields.
    assert len(_GRANT_STATE_ROWS) == 2 ** 5


def test_grant_from_dict_conversion_precedes_field_validation():
    payload = _grant_payload(
        contract_version=2, child_id="", parent_id="", depth=-1, limits="x")
    # Constructor arguments are evaluated before __post_init__, so _as_limits
    # rejects the string before any field value is checked.
    _expect_error(ValueError, "limits must be an object or null",
                  lambda: SubtaskGrant.from_dict(payload),
                  "limits conversion runs before validation")


def test_grant_from_dict_missing_field_precedes_conversion():
    payload = _grant_payload(limits="x")
    del payload["child_id"]
    # _required runs while building arguments, so a missing field outranks the
    # later limits conversion.
    _expect_error(ValueError, "missing required field: child_id",
                  lambda: SubtaskGrant.from_dict(payload),
                  "required-field scan runs first")


def test_grant_from_dict_ignores_unknown_fields_at_both_levels():
    payload = _grant_payload(future_top=1)
    payload["limits"]["future_limit"] = 2
    # Unknown keys are dropped at both levels while known keys keep working.
    grant = SubtaskGrant.from_dict(payload)
    assert grant.limits.max_attempts == 3
    assert set(grant.to_dict()) == set(_GRANT_REQUIRED)
    assert set(grant.to_dict()["limits"]) == set(_LIMIT_FIELD_ORDER)


@pytest.mark.parametrize("child_id", ["c", " c ", "c" * 300],
                         ids=["plain", "padded", "long"])
@pytest.mark.parametrize("depth", [0, 5])
@pytest.mark.parametrize("limits", [SubtaskLimits(),
                                    SubtaskLimits(max_attempts=0, max_turns=1)])
def test_grant_round_trip_legal_rows(child_id, depth, limits):
    # Legal rows survive to_dict/from_dict unchanged, including depth 0 and
    # padded or long child IDs.
    grant = SubtaskGrant(contract_version=1, child_id=child_id,
                         parent_id="parent-1", depth=depth, limits=limits)
    assert SubtaskGrant.from_dict(grant.to_dict()) == grant


# ---------------------------------------------------------------------------
# c. SubtaskUsage and SubtaskReceipt: outcome, usage, summary, result_ref.
# ---------------------------------------------------------------------------

_USAGE_COUNTERS = ("attempts", "tokens", "input_tokens", "output_tokens",
                   "tool_uses", "duration_ms")

_USAGE_COUNTER_VALUE_KINDS = (
    ("none", None, None, "an unreported counter stays None"),
    ("zero", 0, None, "zero is a legitimate observed count"),
    ("one", 1, None, "positive counts are accepted"),
    ("huge", 10**9, None, "no upper bound is enforced"),
    ("negative", -1, " must be non-negative", "negative counts are rejected"),
    ("true", True, " must be an integer",
     "bool fails the exact type(value) is int check"),
    ("false", False, " must be an integer", "bool is not an integer"),
    ("float", 1.5, " must be an integer", "float is not an integer"),
    ("str", "1", " must be an integer", "string digits are not an integer"),
)

_USAGE_COUNTER_CASES = [
    (f"{counter}:{label}", counter, value,
     None if suffix is None else counter + suffix, why)
    for counter in _USAGE_COUNTERS
    for label, value, suffix, why in _USAGE_COUNTER_VALUE_KINDS
]


@pytest.mark.parametrize(
    "label,counter,value,expected,why", _USAGE_COUNTER_CASES,
    ids=[case[0] for case in _USAGE_COUNTER_CASES])
def test_usage_counter_matrix(label, counter, value, expected, why):
    if expected is None:
        # The counter value satisfies its rule, so the usage object builds.
        usage = _expect_ok(lambda: SubtaskUsage(**{counter: value}), why)
        assert getattr(usage, counter) == value
        # The wire form round-trips counters without turning None into zero.
        assert SubtaskUsage.from_dict(usage.to_dict()) == usage
    else:
        _expect_error(ValueError, expected,
                      lambda: SubtaskUsage(**{counter: value}), why)


_USAGE_PRODUCT_LABELS = ("none", "zero", "negative")
_USAGE_PRODUCT_VALUES = {"none": None, "zero": 0, "negative": -1}


def test_usage_product_reports_only_the_first_invalid_counter():
    accepted = 0
    for combo in itertools.product(
            _USAGE_PRODUCT_LABELS, repeat=len(_USAGE_COUNTERS)):
        values = {counter: _USAGE_PRODUCT_VALUES[label]
                  for counter, label in zip(_USAGE_COUNTERS, combo)}
        expected = None
        culprit = None
        for counter in _USAGE_COUNTERS:
            if values[counter] == -1:
                expected = f"{counter} must be non-negative"
                culprit = counter
                break
        if expected is None:
            # Only None and zero appear, so every counter satisfies its rule.
            _expect_ok(lambda: SubtaskUsage(**values), combo)
            accepted += 1
        else:
            # The constructor walks counters in declaration order.
            _expect_error(ValueError, expected,
                          lambda: SubtaskUsage(**values),
                          f"{combo}: first invalid counter is {culprit}")
    # Two legal labels per counter.
    assert accepted == 2 ** len(_USAGE_COUNTERS)


@pytest.mark.parametrize("value,expected,why", [
    (True, None, "True is a boolean"),
    (False, None, "False is a boolean"),
    (None, "usage_complete must be a boolean", "None is not a boolean"),
    (0, "usage_complete must be a boolean", "int 0 is not a boolean"),
    (1, "usage_complete must be a boolean", "int 1 is not a boolean"),
    ("true", "usage_complete must be a boolean", "string is not a boolean"),
    (1.0, "usage_complete must be a boolean", "float is not a boolean"),
], ids=["true", "false", "none", "zero", "one", "str", "float"])
def test_usage_complete_matrix(value, expected, why):
    if expected is None:
        # Boolean values carry the reported/complete distinction.
        assert SubtaskUsage(usage_complete=value).usage_complete is value
    else:
        _expect_error(ValueError, expected,
                      lambda: SubtaskUsage(usage_complete=value), why)


def test_usage_counter_error_precedes_usage_complete_error():
    # Counters are validated before usage_complete, so the counter message wins.
    _expect_error(ValueError, "attempts must be non-negative",
                  lambda: SubtaskUsage(attempts=-1, usage_complete=1),
                  "counter loop precedes the boolean check")


def test_usage_from_dict_defaults_and_conversions():
    # Absent usage is an empty usage, and every counter stays None.
    empty = SubtaskUsage.from_dict({})
    assert empty == SubtaskUsage(usage_complete=False)
    # Unknown keys are ignored.
    assert SubtaskUsage.from_dict({"attempts": 1, "future": 9}).attempts == 1
    # A non-object payload is rejected with the class-specific message.
    _expect_error(ValueError, "SubtaskUsage must be a JSON object",
                  lambda: SubtaskUsage.from_dict("x"), "string is not an object")
    # Nested values are still validated.
    _expect_error(ValueError, "attempts must be non-negative",
                  lambda: SubtaskUsage.from_dict({"attempts": -1}),
                  "nested counters keep their rule")
    original = SubtaskUsage(attempts=1, duration_ms=5, usage_complete=True)
    assert SubtaskUsage.from_dict(original.to_dict()) == original


def _receipt(**overrides):
    fields = {
        "contract_version": 1,
        "child_id": "child-1",
        "parent_id": "parent-1",
        "run_id": "run-1",
        "outcome": "completed",
        "summary": "",
        "result_ref": "",
        "usage": SubtaskUsage(),
        "limits": None,
    }
    fields.update(overrides)
    return SubtaskReceipt(**fields)


_RECEIPT_REQUIRED = ("contract_version", "child_id", "parent_id", "run_id")
_RECEIPT_MISSING = [
    subset
    for size in range(len(_RECEIPT_REQUIRED) + 1)
    for subset in itertools.combinations(_RECEIPT_REQUIRED, size)
]


@pytest.mark.parametrize(
    "missing", _RECEIPT_MISSING,
    ids=["none" if not subset else "+".join(subset)
         for subset in _RECEIPT_MISSING])
def test_receipt_missing_required_field_subsets(missing):
    payload = _receipt().to_dict()
    for field in missing:
        del payload[field]
    if not missing:
        # The complete payload parses; this anchors the empty-subset row.
        assert SubtaskReceipt.from_dict(payload).run_id == "run-1"
        return
    # from_dict calls _required in declaration order, so the earliest missing
    # field supplies the only message.
    first = next(field for field in _RECEIPT_REQUIRED if field in missing)
    _expect_error(ValueError, f"missing required field: {first}",
                  lambda: SubtaskReceipt.from_dict(payload),
                  f"missing subset {missing}")


_RECEIPT_OUTCOMES = ("completed", "failed", "timed_out", "solved", "",
                     " cancelled ", None, True)
_RECEIPT_USAGES = (
    ("instance", SubtaskUsage(), None,
     "a SubtaskUsage instance satisfies the usage rule"),
    ("none", None, "usage must be a SubtaskUsage instance",
     "explicit None is rejected even though the field default is an instance"),
    ("mapping", {"attempts": 1}, "usage must be a SubtaskUsage instance",
     "mapping coercion exists only in from_dict"),
    ("str", "usage", "usage must be a SubtaskUsage instance",
     "a string is not usage"),
)
_RECEIPT_REFS = ("", "artifact-1", " ")
_SUMMARY_LENGTHS = (0, 180, 181, 2001)


def test_receipt_outcome_usage_result_ref_matrix():
    accepted = 0
    for outcome in _RECEIPT_OUTCOMES:
        for usage_label, usage, usage_error, usage_why in _RECEIPT_USAGES:
            for result_ref in _RECEIPT_REFS:
                for length in _SUMMARY_LENGTHS:
                    summary = "s" * length
                    why = (f"outcome={outcome!r} usage={usage_label} "
                           f"result_ref={result_ref!r} summary={length}")
                    if not isinstance(outcome, str) or outcome not in CANONICAL_OUTCOMES:
                        # Text fields are all strings here, so outcome is the
                        # first check that can fail; usage is never reached.
                        _expect_error(
                            ValueError, "outcome must be a canonical outcome",
                            lambda: _receipt(outcome=outcome, usage=usage,
                                             result_ref=result_ref,
                                             summary=summary), why)
                    elif usage_error is not None:
                        # Outcome is legal, so the usage type check is next.
                        _expect_error(
                            ValueError, usage_error,
                            lambda: _receipt(outcome=outcome, usage=usage,
                                             result_ref=result_ref,
                                             summary=summary), usage_why)
                    else:
                        # All checks pass; result_ref truthiness selects the cap.
                        receipt = _expect_ok(
                            lambda: _receipt(outcome=outcome, usage=usage,
                                             result_ref=result_ref,
                                             summary=summary), why)
                        cap = 180 if result_ref else 2000
                        assert receipt.summary == "s" * min(length, cap)
                        assert len(receipt.summary) == min(length, cap)
                        accepted += 1
    # Three legal outcomes x one legal usage x three refs x four lengths.
    assert accepted == 3 * 1 * 3 * 4


@pytest.mark.parametrize("outcome", sorted(CANONICAL_OUTCOMES))
def test_receipt_accepts_every_canonical_outcome(outcome):
    # Every value of CANONICAL_OUTCOMES is accepted and preserved unchanged.
    receipt = _receipt(outcome=outcome)
    assert receipt.outcome == outcome
    assert receipt.to_dict()["outcome"] == outcome


_RECEIPT_TEXT_FIELDS = ("session_id", "reason", "summary", "result_ref",
                        "domain", "domain_status")
_RECEIPT_TEXT_VALUES = (
    ("empty", "", None, "empty text is allowed for these fields"),
    ("text", "value", None, "arbitrary text is allowed"),
    ("none", None, " must be a string", "None is not text"),
    ("int", 1, " must be a string", "an integer is not text"),
    ("bytes", b"x", " must be a string", "bytes are not str"),
    ("list", ["x"], " must be a string", "a list is not text"),
)
_RECEIPT_TEXT_CASES = [
    (f"{field}:{label}", field, value,
     None if suffix is None else field + suffix, why)
    for field in _RECEIPT_TEXT_FIELDS
    for label, value, suffix, why in _RECEIPT_TEXT_VALUES
]


@pytest.mark.parametrize(
    "label,field,value,expected,why", _RECEIPT_TEXT_CASES,
    ids=[case[0] for case in _RECEIPT_TEXT_CASES])
def test_receipt_text_field_matrix(label, field, value, expected, why):
    if expected is None:
        # The field accepts text; the receipt then builds with all defaults.
        receipt = _expect_ok(lambda: _receipt(**{field: value}), why)
        assert getattr(receipt, field) == value
    else:
        # A non-string text field is rejected by _check_text.
        _expect_error(ValueError, expected,
                      lambda: _receipt(**{field: value}), why)


_RECEIPT_ID_FIELDS = ("child_id", "parent_id", "run_id")
_RECEIPT_ID_CASES = [
    (f"{field}:{label}", field, value,
     None if suffix is None else field + suffix, why)
    for field in _RECEIPT_ID_FIELDS
    for label, value, suffix, why in (
        ("ok", "id-1", None, "non-empty text identifies the run"),
        ("padded", " id-1 ", None,
         "emptiness uses strip but the stored value is not trimmed"),
        ("overlong", "i" * 10_000, None,
         "receipt IDs have no upper length bound"),
        ("empty", "", " must be a non-empty string", "empty text is not an ID"),
        ("blank", "   ", " must be a non-empty string",
         "whitespace-only text strips to empty"),
        ("none", None, " must be a non-empty string", "None is not text"),
        ("int", 7, " must be a non-empty string", "integers are not text"),
    )
]


@pytest.mark.parametrize(
    "label,field,value,expected,why", _RECEIPT_ID_CASES,
    ids=[case[0] for case in _RECEIPT_ID_CASES])
def test_receipt_id_field_matrix(label, field, value, expected, why):
    if expected is None:
        # Acceptable identifier text, including padded and very long values.
        receipt = _expect_ok(lambda: _receipt(**{field: value}), why)
        assert getattr(receipt, field) == value
    else:
        _expect_error(ValueError, expected,
                      lambda: _receipt(**{field: value}), why)


@pytest.mark.parametrize(
    "label,value,expected,why", _CONTRACT_VERSION_CASES,
    ids=[case[0] for case in _CONTRACT_VERSION_CASES])
def test_receipt_contract_version_matrix(label, value, expected, why):
    if expected is None:
        # Version 1 is the only accepted receipt version.
        assert _receipt(contract_version=value).contract_version == 1
    else:
        _expect_error(ValueError, expected,
                      lambda: _receipt(contract_version=value), why)


@pytest.mark.parametrize("value,expected,why", [
    (None, None, "null retryable means unknown and is allowed"),
    (True, None, "True is a boolean"),
    (False, None, "False is a boolean"),
    (0, "retryable must be a boolean or null", "int 0 is not a boolean"),
    (1, "retryable must be a boolean or null", "int 1 is not a boolean"),
    ("true", "retryable must be a boolean or null", "text is not a boolean"),
    (1.0, "retryable must be a boolean or null", "float is not a boolean"),
], ids=["none", "true", "false", "zero", "one", "str", "float"])
def test_receipt_retryable_matrix(value, expected, why):
    if expected is None:
        # None plus both booleans are the legal tri-state.
        assert _receipt(retryable=value).retryable is value
    else:
        _expect_error(ValueError, expected,
                      lambda: _receipt(retryable=value), why)


@pytest.mark.parametrize("length", (0, 179, 180, 181, 1999, 2000, 2001, 5000),
                         ids=lambda value: f"len{value}")
@pytest.mark.parametrize("result_ref", ("", " ", "artifact-1"),
                         ids=["none", "blank", "ref"])
def test_receipt_summary_truncation_matrix(length, result_ref):
    receipt = _receipt(summary="s" * length, result_ref=result_ref)
    # A truthy result_ref selects the short 180 cap; note a blank ref is truthy.
    cap = 180 if result_ref else 2000
    assert receipt.summary == "s" * min(length, cap)
    assert len(receipt.summary) == min(length, cap)
    # result_ref itself is never truncated, whatever the summary length is.
    assert receipt.result_ref == result_ref


def test_receipt_summary_truncation_runs_after_validation():
    # An illegal outcome fails before truncation can rewrite the summary.
    _expect_error(ValueError, "outcome must be a canonical outcome",
                  lambda: _receipt(outcome="solved", summary="s" * 5000),
                  "validation precedes the silent summary truncation")


def test_receipt_usage_none_is_rejected_only_by_the_constructor():
    # Explicit None differs from the SubtaskUsage() default the field declares.
    _expect_error(ValueError, "usage must be a SubtaskUsage instance",
                  lambda: _receipt(usage=None),
                  "constructor does not coerce None")
    payload = _receipt().to_dict()
    payload["usage"] = None
    # from_dict maps None to an empty usage with usage_complete False.
    converted = SubtaskReceipt.from_dict(payload)
    assert converted.usage == SubtaskUsage()
    assert converted.usage.usage_complete is False
    # A mapping is converted by from_dict even though the constructor rejects it.
    payload["usage"] = {"attempts": 2}
    assert SubtaskReceipt.from_dict(payload).usage.attempts == 2
    # The conversion error uses the _as_usage wording, not the constructor's.
    payload["usage"] = "u"
    _expect_error(ValueError, "usage must be an object or null",
                  lambda: SubtaskReceipt.from_dict(payload),
                  "string is neither an object nor null")


def test_receipt_limits_constructor_vs_from_dict():
    # None is fine either way; the constructor does not coerce mappings.
    assert _receipt(limits=None).limits is None
    _expect_error(ValueError, "limits must be a SubtaskLimits instance",
                  lambda: _receipt(limits={}),
                  "constructor requires an instance")
    payload = _receipt().to_dict()
    payload["limits"] = None
    assert SubtaskReceipt.from_dict(payload).limits is None
    payload["limits"] = {}
    # from_dict converts the mapping into an empty SubtaskLimits.
    assert SubtaskReceipt.from_dict(payload).limits == SubtaskLimits()
    payload["limits"] = "x"
    _expect_error(ValueError, "limits must be an object or null",
                  lambda: SubtaskReceipt.from_dict(payload),
                  "non-mapping non-None limits are rejected")
    payload["limits"] = {"max_turns": 0}
    _expect_error(ValueError, "max_turns must be greater than zero",
                  lambda: SubtaskReceipt.from_dict(payload),
                  "converted limits keep the inner validation")


def test_receipt_from_dict_conversion_precedes_field_validation():
    payload = _receipt().to_dict()
    payload.update(contract_version=2, child_id="", parent_id="", run_id="")
    payload["usage"] = "u"
    # Arguments are evaluated before __post_init__, so _as_usage rejects the
    # string before the contract version is ever checked.
    _expect_error(ValueError, "usage must be an object or null",
                  lambda: SubtaskReceipt.from_dict(payload),
                  "usage conversion precedes validation")


def test_receipt_from_dict_missing_field_precedes_conversion():
    payload = _receipt().to_dict()
    del payload["child_id"]
    payload["usage"] = "u"
    # _required runs while building arguments, so the missing field wins over
    # the later usage conversion.
    _expect_error(ValueError, "missing required field: child_id",
                  lambda: SubtaskReceipt.from_dict(payload),
                  "required-field scan runs first")


def test_receipt_from_dict_usage_precedes_limits():
    payload = _receipt().to_dict()
    payload["contract_version"] = 2
    payload["usage"] = {"attempts": -1}
    payload["limits"] = "x"
    # usage is evaluated before limits and both run before constructor checks.
    _expect_error(ValueError, "attempts must be non-negative",
                  lambda: SubtaskReceipt.from_dict(payload),
                  "usage content is validated before limits")


@pytest.mark.parametrize("payload", [None, [], "x", 3],
                         ids=["none", "list", "str", "int"])
def test_receipt_from_dict_requires_a_mapping(payload):
    # The payload itself must be a Mapping before any field is read.
    _expect_error(ValueError, "SubtaskReceipt must be a JSON object",
                  lambda: SubtaskReceipt.from_dict(payload), repr(payload))


@pytest.mark.parametrize("overrides,expected,why", [
    ({"summary": 1, "outcome": "bogus"}, "summary must be a string",
     "text checks precede outcome validity"),
    ({"outcome": "bogus", "retryable": 1},
     "outcome must be a canonical outcome", "outcome precedes retryable"),
    ({"retryable": 1, "usage": None}, "retryable must be a boolean or null",
     "retryable precedes usage"),
    ({"usage": None, "limits": {}}, "usage must be a SubtaskUsage instance",
     "usage precedes limits"),
    ({"contract_version": 2, "child_id": ""}, "contract_version must be 1",
     "version precedes the identifier checks"),
    ({"child_id": "", "parent_id": ""}, "child_id must be a non-empty string",
     "identifiers follow declaration order"),
], ids=["summary-before-outcome", "outcome-before-retryable",
        "retryable-before-usage", "usage-before-limits",
        "version-before-ids", "child-before-parent"])
def test_receipt_validation_order(overrides, expected, why):
    _expect_error(ValueError, expected, lambda: _receipt(**overrides), why)


# ---------------------------------------------------------------------------
# d. DomainOutcome: status x authority x evidence, tokens, reason, version.
# ---------------------------------------------------------------------------

_TRUSTED_AUTHORITIES = ("human", "host_receipt", "automated_check")
_OUTCOME_STATUSES = ("not_evaluated", "accepted", "rejected", "needs_review",
                     "needs_reconciliation", "failed")
_OUTCOME_AUTHORITIES = (*_TRUSTED_AUTHORITIES, "model", "Human", "system")
_OUTCOME_EVIDENCE = (("empty", ()), ("one", ("e1",)),
                     ("duplicate", ("e1", "e1")))
_ACCEPTED_MESSAGE = "accepted domain outcome requires trusted authority and evidence"
_EVIDENCE_MESSAGE = "domain outcome evidence references are invalid"


def _outcome(**overrides):
    fields = {
        "domain": "ctf",
        "task_id": "task-1",
        "status": "rejected",
        "authority": "model",
    }
    fields.update(overrides)
    return DomainOutcome(**fields)


def test_outcome_status_authority_evidence_matrix():
    accepted = 0
    for status in _OUTCOME_STATUSES:
        for authority in _OUTCOME_AUTHORITIES:
            for evidence_label, evidence in _OUTCOME_EVIDENCE:
                why = (f"status={status} authority={authority} "
                       f"evidence={evidence_label}")
                if evidence_label == "duplicate":
                    # Duplicates fail the evidence check before acceptance runs.
                    _expect_error(
                        ProtocolError, _EVIDENCE_MESSAGE,
                        lambda: _outcome(status=status, authority=authority,
                                         evidence_refs=evidence), why)
                elif (status == "accepted"
                      and (authority not in _TRUSTED_AUTHORITIES or not evidence)):
                    # accepted demands a trusted authority and at least one ref.
                    _expect_error(
                        ProtocolError, _ACCEPTED_MESSAGE,
                        lambda: _outcome(status=status, authority=authority,
                                         evidence_refs=evidence), why)
                else:
                    # Non-accepted statuses accept any token authority and any
                    # valid evidence shape; accepted needs both conditions.
                    outcome = _expect_ok(
                        lambda: _outcome(status=status, authority=authority,
                                         evidence_refs=evidence), why)
                    # The wire form round-trips every successful combination.
                    assert DomainOutcome.from_dict(outcome.to_dict()) == outcome
                    accepted += 1
    # Non-accepted: 5 statuses x 6 authorities x 2 legal evidence shapes = 60.
    # Accepted: 3 trusted authorities x 1 evidence shape = 3.
    assert accepted == 63


@pytest.mark.parametrize("authority,evidence,legal,why", [
    ("human", ("e",), True, "human authority plus evidence satisfies acceptance"),
    ("host_receipt", ("e",), True,
     "host receipt is a trusted acceptance authority"),
    ("automated_check", ("e",), True,
     "automated check is a trusted acceptance authority"),
    ("Human", ("e",), False, "authority matching is case-sensitive"),
    ("model", ("e",), False, "model authority is not trusted for acceptance"),
    ("human", (), False, "trusted authority without evidence is insufficient"),
    ("model", (), False, "both acceptance conditions fail"),
], ids=["human", "host", "automated", "case", "model", "no-evidence", "none"])
def test_outcome_accepted_requires_both_conditions(authority, evidence, legal, why):
    if legal:
        # Both conditions hold, so the accepted outcome constructs.
        outcome = _expect_ok(
            lambda: _outcome(status="accepted", authority=authority,
                             evidence_refs=evidence), why)
        assert outcome.status == "accepted"
    else:
        _expect_error(
            ProtocolError, _ACCEPTED_MESSAGE,
            lambda: _outcome(status="accepted", authority=authority,
                             evidence_refs=evidence), why)


@pytest.mark.parametrize("status", [status for status in _OUTCOME_STATUSES
                                    if status != "accepted"])
def test_outcome_non_accepted_statuses_skip_trust_requirements(status):
    # Only accepted is gated; the other statuses allow an untrusted authority.
    outcome = _outcome(status=status, authority="model")
    assert outcome.evidence_refs == ()
    assert outcome.status == status


_OUTCOME_TOKEN_FIELDS = ("domain", "task_id", "authority")
_OUTCOME_TOKEN_VALUES = (
    ("ok", "ok", None, "ordinary token text is accepted"),
    ("max", "x" * 256, None, "256 characters is the inclusive boundary"),
    ("over", "x" * 257, " must be a short token",
     "257 characters exceeds the token bound"),
    ("empty", "", " must be non-empty text", "empty text cannot name a token"),
    ("blank", " ", " must be non-empty text", "whitespace strips to empty"),
    ("space", "a b", " must be a short token", "internal space is whitespace"),
    ("tab", "a\tb", " must be a short token", "tab is whitespace"),
    ("newline", "a\nb", " must be a short token", "newline is whitespace"),
    ("none", None, " must be non-empty text", "None is not text"),
    ("int", 7, " must be non-empty text", "integers are not text"),
    ("bool", True, " must be non-empty text", "bool is not text"),
    ("bytes", b"a", " must be non-empty text", "bytes are not str"),
)
_OUTCOME_TOKEN_CASES = [
    (f"{field}:{label}", field, value,
     None if suffix is None else f"domain outcome {field}{suffix}", why)
    for field in _OUTCOME_TOKEN_FIELDS
    for label, value, suffix, why in _OUTCOME_TOKEN_VALUES
]


@pytest.mark.parametrize(
    "label,field,value,expected,why", _OUTCOME_TOKEN_CASES,
    ids=[case[0] for case in _OUTCOME_TOKEN_CASES])
def test_outcome_token_matrix(label, field, value, expected, why):
    overrides = {field: value}
    if expected is None:
        # The token satisfies the text and length rules; status stays rejected
        # so the acceptance rule cannot interfere.
        outcome = _expect_ok(lambda: _outcome(**overrides), why)
        assert getattr(outcome, field) == value
    else:
        # All three identifiers share the same token rule and message shape.
        _expect_error(ProtocolError, expected,
                      lambda: _outcome(**overrides), why)


_OUTCOME_EVIDENCE_CASES = (
    ("empty", (), None, "empty evidence is allowed for non-accepted statuses"),
    ("one", ("e1",), None, "one well-formed reference is accepted"),
    ("two", ("e1", "e2"), None, "several distinct references are accepted"),
    ("max", tuple(f"e{i}" for i in range(64)), None,
     "64 references is the inclusive maximum"),
    ("over", tuple(f"e{i}" for i in range(65)), "invalid",
     "65 references exceeds the maximum"),
    ("empty-string", ("",), "invalid", "empty text is not a reference"),
    ("blank", (" ",), "invalid", "whitespace-only text is not a reference"),
    ("non-str", (1,), "invalid", "references must be strings"),
    ("bytes", (b"e",), "invalid", "bytes are not str"),
    ("max-len", ("x" * 1024,), None,
     "1024 characters is the inclusive per-reference bound"),
    ("over-len", ("x" * 1025,), "invalid",
     "1025 characters exceeds the per-reference bound"),
    ("list", ["e1"], "invalid",
     "the constructor requires a tuple even though from_dict converts lists"),
    ("bare-str", "e1", "invalid", "a bare string is not a tuple"),
    ("duplicate", ("e1", "e1"), "invalid",
     "duplicates are rejected before the acceptance rule"),
)


@pytest.mark.parametrize(
    "label,evidence,expected,why", _OUTCOME_EVIDENCE_CASES,
    ids=[case[0] for case in _OUTCOME_EVIDENCE_CASES])
def test_outcome_evidence_matrix(label, evidence, expected, why):
    if expected is None:
        # A tuple of distinct non-empty strings within bounds is accepted.
        outcome = _expect_ok(
            lambda: _outcome(status="rejected", authority="model",
                             evidence_refs=evidence), why)
        assert outcome.evidence_refs == evidence
    else:
        # Every evidence defect shares one message.
        _expect_error(
            ProtocolError, _EVIDENCE_MESSAGE,
            lambda: _outcome(status="rejected", authority="model",
                             evidence_refs=evidence), why)


@pytest.mark.parametrize("overrides,expected,why", [
    ({"reason": ""}, None, "empty reason text is allowed"),
    ({"reason": "r" * 2000}, None, "2000 characters is the inclusive bound"),
    ({"reason": "r" * 2001},
     "domain outcome reason must be text up to 2000 characters",
     "2001 characters exceeds the reason bound"),
    ({"reason": None},
     "domain outcome reason must be text up to 2000 characters",
     "None is not reason text"),
    ({"reason": 1},
     "domain outcome reason must be text up to 2000 characters",
     "an integer is not reason text"),
    ({"contract_version": 1}, None, "version 1 is the only accepted version"),
    ({"contract_version": 2}, "unsupported domain outcome contract version",
     "another integer version is rejected"),
    ({"contract_version": 0}, "unsupported domain outcome contract version",
     "0 is not the current version"),
    ({"contract_version": -1}, "unsupported domain outcome contract version",
     "negative versions are rejected"),
    ({"contract_version": True}, "unsupported domain outcome contract version",
     "bool fails the exact type is int check"),
    ({"contract_version": 1.0}, "unsupported domain outcome contract version",
     "float 1.0 is not the integer 1"),
    ({"contract_version": "1"}, "unsupported domain outcome contract version",
     "string digits are not an integer"),
    ({"contract_version": None}, "unsupported domain outcome contract version",
     "None cannot name a version"),
], ids=["reason-empty", "reason-max", "reason-over", "reason-none",
        "reason-int", "version-one", "version-two", "version-zero",
        "version-negative", "version-bool", "version-float", "version-str",
        "version-none"])
def test_outcome_reason_and_version_matrix(overrides, expected, why):
    if expected is None:
        # The reason or version value is within its rule.
        _expect_ok(lambda: _outcome(**overrides), why)
    else:
        _expect_error(ProtocolError, expected,
                      lambda: _outcome(**overrides), why)


@pytest.mark.parametrize("overrides,expected,why", [
    ({"domain": "", "status": "bogus"},
     "domain outcome domain must be non-empty text",
     "identifier tokens are checked before status"),
    ({"status": "bogus", "evidence_refs": ["e1"]},
     "unsupported domain outcome status",
     "status is checked before the evidence shape"),
    ({"authority": "model", "evidence_refs": ("e1", "e1")},
     _EVIDENCE_MESSAGE, "evidence is checked before the acceptance rule"),
    ({"status": "accepted", "authority": "model", "reason": 1},
     _ACCEPTED_MESSAGE, "the acceptance rule precedes reason"),
    ({"status": "accepted", "authority": "human",
      "evidence_refs": ("e1",), "reason": 1, "contract_version": 2},
     "domain outcome reason must be text up to 2000 characters",
     "reason is checked before version"),
], ids=["tokens-before-status", "status-before-evidence",
        "evidence-before-accepted", "accepted-before-reason",
        "reason-before-version"])
def test_outcome_constructor_validation_order(overrides, expected, why):
    _expect_error(ProtocolError, expected,
                  lambda: _outcome(**overrides), why)


_OUTCOME_PAYLOAD_KEYS = ("contract_version", "domain", "task_id", "status",
                         "authority", "evidence_refs", "reason")


def _outcome_payload(**overrides):
    payload = {
        "contract_version": 1,
        "domain": "ctf",
        "task_id": "task-1",
        "status": "rejected",
        "authority": "model",
        "evidence_refs": [],
        "reason": "",
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("payload", [None, [], "x", 3],
                         ids=["none", "list", "str", "int"])
def test_outcome_from_dict_requires_an_object(payload):
    # The first from_dict check accepts Mapping payloads only.
    _expect_error(ProtocolError, "domain outcome must be an object",
                  lambda: DomainOutcome.from_dict(payload), repr(payload))


@pytest.mark.parametrize("missing", _OUTCOME_PAYLOAD_KEYS,
                         ids=_OUTCOME_PAYLOAD_KEYS)
def test_outcome_from_dict_requires_the_exact_field_set(missing):
    payload = _outcome_payload()
    del payload[missing]
    # Every key is required on the wire, even reason, which has a default.
    _expect_error(ProtocolError, "domain outcome fields do not match its contract",
                  lambda: DomainOutcome.from_dict(payload),
                  f"missing {missing}")


def test_outcome_from_dict_rejects_extra_fields():
    payload = _outcome_payload(future=1)
    # Unknown fields are rejected here, unlike SubtaskReceipt and SubtaskLimits.
    _expect_error(ProtocolError, "domain outcome fields do not match its contract",
                  lambda: DomainOutcome.from_dict(payload), "extra future key")


@pytest.mark.parametrize("evidence", ["e", None, 1, {"e"}, b"e"],
                         ids=["str", "none", "int", "set", "bytes"])
def test_outcome_from_dict_requires_an_evidence_array(evidence):
    payload = _outcome_payload(evidence_refs=evidence)
    # The container must be a list or tuple before values are inspected.
    _expect_error(ProtocolError,
                  "domain outcome evidence references must be an array",
                  lambda: DomainOutcome.from_dict(payload), repr(evidence))


def test_outcome_from_dict_converts_lists_and_round_trips():
    payload = _outcome_payload(status="accepted", authority="human",
                               evidence_refs=["r1", "r2"])
    # A list input is normalized to the constructor's tuple form.
    outcome = DomainOutcome.from_dict(payload)
    assert outcome.evidence_refs == ("r1", "r2")
    assert DomainOutcome.from_dict(outcome.to_dict()) == outcome


def test_outcome_from_dict_duplicate_evidence_is_rejected():
    payload = _outcome_payload(evidence_refs=["e1", "e1"])
    # The conversion succeeds, then the constructor rejects duplicates.
    _expect_error(ProtocolError, _EVIDENCE_MESSAGE,
                  lambda: DomainOutcome.from_dict(payload), "duplicate list refs")


def test_outcome_from_dict_container_check_precedes_validation():
    payload = _outcome_payload(status="bogus", evidence_refs="e1")
    # The array check runs before the constructor, masking the status error.
    _expect_error(ProtocolError,
                  "domain outcome evidence references must be an array",
                  lambda: DomainOutcome.from_dict(payload),
                  "status error would only come later")


def test_outcome_from_dict_field_set_check_precedes_array_check():
    payload = _outcome_payload(evidence_refs="e1", future=1)
    # The exact-key check is the first test after the Mapping test.
    _expect_error(ProtocolError, "domain outcome fields do not match its contract",
                  lambda: DomainOutcome.from_dict(payload),
                  "extra key masks the evidence container error")


def test_outcome_public_canonical_sets_are_stable():
    # These are the exact sets the acceptance rule consults.
    assert DomainOutcome._STATUSES == frozenset({
        "not_evaluated", "accepted", "rejected", "needs_review",
        "needs_reconciliation", "failed"})
    assert DomainOutcome._ACCEPTANCE_AUTHORITIES == frozenset(_TRUSTED_AUTHORITIES)


# ---------------------------------------------------------------------------
# e. validate_adapter: missing, non-callable and mis-typed members.
# ---------------------------------------------------------------------------

_REQUIRED_ADAPTER_METHODS = ("task_budget", "task_deadline", "build_runtime",
                             "handle_result", "handle_skip")


def _adapter(drop=(), **overrides):
    members = {
        "session_id": "session",
        "task_id": "task",
        "request_id": "request",
        "task_budget": lambda: {},
        "task_deadline": lambda: None,
        "build_runtime": lambda **kwargs: None,
        "handle_result": lambda result: TurnDecision(True, "completed"),
        "handle_skip": lambda: TurnDecision(True, "completed"),
        "subtask_refs": (),
    }
    for name in drop:
        members.pop(name, None)
    members.update(overrides)
    return SimpleNamespace(**members)


_ADAPTER_MISSING_SUBSETS = [
    subset
    for size in range(len(_REQUIRED_ADAPTER_METHODS) + 1)
    for subset in itertools.combinations(_REQUIRED_ADAPTER_METHODS, size)
]


@pytest.mark.parametrize(
    "missing", _ADAPTER_MISSING_SUBSETS,
    ids=["none" if not subset else "+".join(subset)
         for subset in _ADAPTER_MISSING_SUBSETS])
def test_adapter_missing_method_subsets(missing):
    adapter = _adapter(drop=missing)
    problems = validate_adapter(adapter)
    # Missing methods are reported in _REQUIRED_METHODS order.  When any method
    # is missing the function returns before probing return values, so no other
    # problem can appear in the list.
    expected = [f"missing method: {name}"
                for name in _REQUIRED_ADAPTER_METHODS if name in missing]
    assert problems == expected


@pytest.mark.parametrize("member", _REQUIRED_ADAPTER_METHODS,
                         ids=_REQUIRED_ADAPTER_METHODS)
@pytest.mark.parametrize("value", [None, 5, "text"], ids=["none", "int", "str"])
def test_adapter_non_callable_member_is_reported_as_missing(member, value):
    # The callable() test fails, and the message says "missing" even though the
    # attribute exists, which is the source's wording.
    problems = validate_adapter(_adapter(**{member: value}))
    assert problems == [f"missing method: {member}"]


def test_adapter_missing_method_short_circuits_return_probes():
    calls = []

    def budget():
        calls.append("task_budget")
        raise RuntimeError("should not run")

    adapter = _adapter(drop=("handle_skip",), task_budget=budget)
    # Only the missing method is reported; task_budget is never invoked.
    assert validate_adapter(adapter) == ["missing method: handle_skip"]
    assert calls == []


_ADAPTER_BUDGET_CASES = (
    ("dict", lambda: {}, [],
     "a dict is the canonical mapping"),
    ("dict-entry", lambda: {"max_attempts": 1}, [],
     "mapping contents are not inspected"),
    ("proxy", lambda: MappingProxyType({}), [],
     "MappingProxy has a keys attribute, so it passes"),
    ("keys-attr", lambda: SimpleNamespace(keys=1), [],
     "any object exposing keys passes even when keys is not callable"),
    ("str", lambda: "text", ["task_budget must return a mapping"],
     "a string is not a mapping and has no keys attribute"),
    ("list", lambda: [1], ["task_budget must return a mapping"],
     "a list has no keys attribute"),
    ("int", lambda: 5, ["task_budget must return a mapping"],
     "an integer has no keys attribute"),
    ("none", lambda: None, ["task_budget must return a mapping"],
     "None has no keys attribute"),
    ("raises-value", _raiser(ValueError("boom")),
     ["task_budget raised: ValueError: boom"],
     "an exception becomes one readable problem"),
    ("raises-runtime", _raiser(RuntimeError("boom")),
     ["task_budget raised: RuntimeError: boom"],
     "the exception type is preserved in the message"),
)


@pytest.mark.parametrize(
    "label,budget,expected,why", _ADAPTER_BUDGET_CASES,
    ids=[case[0] for case in _ADAPTER_BUDGET_CASES])
def test_adapter_budget_matrix(label, budget, expected, why):
    problems = validate_adapter(_adapter(task_budget=budget))
    assert problems == expected, why


_ADAPTER_DEADLINE_CASES = (
    ("none", lambda: None, [], "None means no hard deadline"),
    ("zero", lambda: 0, [], "int zero is a number"),
    ("one", lambda: 1, [], "an int is accepted"),
    ("huge", lambda: 10**9, [], "an int is accepted"),
    ("negative", lambda: -1, [], "the validator does not check the sign"),
    ("float", lambda: 1.5, [], "a float is accepted"),
    ("nan", lambda: float("nan"), [], "nan is still a float"),
    ("inf", lambda: float("inf"), [], "inf is still a float"),
    ("true", lambda: True, ["task_deadline must return None or a number"],
     "bool is rejected by the exact type membership test"),
    ("false", lambda: False, ["task_deadline must return None or a number"],
     "False is exactly type bool, not int"),
    ("str", lambda: "0", ["task_deadline must return None or a number"],
     "a string is not a number"),
    ("bytes", lambda: b"0", ["task_deadline must return None or a number"],
     "bytes are not a number"),
    ("complex", lambda: 1j, ["task_deadline must return None or a number"],
     "complex is not int or float"),
    ("object", lambda: object(), ["task_deadline must return None or a number"],
     "an arbitrary object is not a number"),
    ("raises", _raiser(KeyError("d")),
     ["task_deadline raised: KeyError: 'd'"],
     "an exception becomes one readable problem"),
)


@pytest.mark.parametrize(
    "label,deadline,expected,why", _ADAPTER_DEADLINE_CASES,
    ids=[case[0] for case in _ADAPTER_DEADLINE_CASES])
def test_adapter_deadline_matrix(label, deadline, expected, why):
    problems = validate_adapter(_adapter(task_deadline=deadline))
    assert problems == expected, why


_ADAPTER_REFS_CASES = (
    ("missing", {}, [], "an absent attribute defaults to the empty tuple"),
    ("empty", {"subtask_refs": ()}, [], "an empty tuple is valid"),
    ("one", {"subtask_refs": ("a",)}, [], "a tuple of one string is valid"),
    ("two", {"subtask_refs": ("a", "b")}, [], "strings in a tuple are valid"),
    ("list", {"subtask_refs": ["a"]}, ["subtask_refs must be a tuple of strings"],
     "a list is rejected even when its contents are strings"),
    ("mixed", {"subtask_refs": ("a", 1)},
     ["subtask_refs must be a tuple of strings"],
     "every element must be a string"),
    ("none", {"subtask_refs": None},
     ["subtask_refs must be a tuple of strings"], "None is not a tuple"),
    ("bare-str", {"subtask_refs": "ab"},
     ["subtask_refs must be a tuple of strings"],
     "a string is a sequence of strings but not a tuple"),
    ("set", {"subtask_refs": {"a"}},
     ["subtask_refs must be a tuple of strings"], "a set is not a tuple"),
    ("bytes", {"subtask_refs": (b"a",)},
     ["subtask_refs must be a tuple of strings"], "bytes are not str"),
)


@pytest.mark.parametrize(
    "label,overrides,expected,why", _ADAPTER_REFS_CASES,
    ids=[case[0] for case in _ADAPTER_REFS_CASES])
def test_adapter_subtask_refs_matrix(label, overrides, expected, why):
    problems = validate_adapter(_adapter(**overrides))
    assert problems == expected, why


class _RaisingRefsAdapter:
    session_id = "session"
    task_id = "task"
    request_id = "request"

    def task_budget(self):
        return {}

    def task_deadline(self):
        return None

    def build_runtime(self, **kwargs):
        return None

    def handle_result(self, result):
        return TurnDecision(True, "completed")

    def handle_skip(self):
        return TurnDecision(True, "completed")

    @property
    def subtask_refs(self):
        raise RuntimeError("refs unavailable")


def test_adapter_subtask_refs_property_error_escapes():
    # getattr is not wrapped in try/except, so a failing property propagates
    # instead of becoming a problem string.
    with pytest.raises(RuntimeError, match="refs unavailable"):
        validate_adapter(_RaisingRefsAdapter())


def test_adapter_reports_problems_in_fixed_order():
    adapter = _adapter(task_budget=lambda: "no",
                       task_deadline=lambda: True,
                       subtask_refs=None)
    # All three checks run and report in source order: budget, deadline, refs.
    assert validate_adapter(adapter) == [
        "task_budget must return a mapping",
        "task_deadline must return None or a number",
        "subtask_refs must be a tuple of strings",
    ]


def test_adapter_never_invokes_handle_or_build_methods():
    calls = []

    def build_runtime(**kwargs):
        calls.append("build_runtime")
        return object()

    def handle_result(result):
        calls.append("handle_result")
        raise NotImplementedError

    def handle_skip():
        calls.append("handle_skip")
        raise NotImplementedError

    adapter = _adapter(build_runtime=build_runtime,
                       handle_result=handle_result,
                       handle_skip=handle_skip)
    # Construction and handlers may have effects, so the self-check only
    # requires these members to be callable.
    assert validate_adapter(adapter) == []
    assert calls == []


def test_adapter_base_class_reports_unbound_ids_and_raising_methods():
    assert validate_adapter(TaskAdapter()) == [
        "adapter.session_id must be a string",
        "adapter.task_id must be a string",
        "adapter.request_id must be a string",
        "task_budget raised: NotImplementedError: ",
        "task_deadline raised: NotImplementedError: ",
    ]
