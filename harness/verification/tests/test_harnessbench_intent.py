"""The adapter's half of intent arbitration: the question the domain writes.

The kernel decides *when* to ask; the harnessbench adapter decides *what*
the question says and whether the failure is worth asking about at all.
The question must be automatic (the model commits to a reading and keeps
working) and must never paper over a failure the permission layer decided.
"""
from __future__ import annotations

from adapters.harnessbench import ProgrammingIntentArbitrator
from adapters.harnessbench.intent import _POLICY_REFUSAL_MARKERS
from oi_core.engine.arbitration import ArbitrationEvidence, ArbitrationTrigger


def _evidence(**overrides) -> ArbitrationEvidence:
    base = dict(trigger=ArbitrationTrigger.REPEATED_CALL, tool_name="run_python",
                status="failed", error="Error: probe refused",
                arguments={"code": "print(1)"})
    base.update(overrides)
    return ArbitrationEvidence(**base)


def test_the_question_commits_the_model_to_a_reading():
    message = ProgrammingIntentArbitrator().arbitrate(_evidence())
    assert message is not None
    assert "Do not list every possibility" in message
    assert "do not stop to wait" in message
    assert "fits that goal best" in message


def test_the_question_names_the_failing_call():
    message = ProgrammingIntentArbitrator().arbitrate(_evidence())
    assert message is not None
    assert "run_python" in message
    assert "print(1)" in message
    assert "Error: probe refused" in message


def test_an_exact_repeat_gets_a_repeat_opening():
    message = ProgrammingIntentArbitrator().arbitrate(_evidence())
    assert message is not None
    assert "repeated with identical arguments" in message


def test_a_rejection_streak_gets_a_streak_opening():
    message = ProgrammingIntentArbitrator().arbitrate(_evidence(
        trigger=ArbitrationTrigger.REPEATED_REJECTION,
        distinct_rejections=3))
    assert message is not None
    assert "3 distinct rejected argument sets" in message


def test_an_unknown_tool_gets_a_name_opening():
    message = ProgrammingIntentArbitrator().arbitrate(_evidence(
        error="Error: unknown tool rnu_python"))
    assert message is not None
    assert "not in the tool list" in message


def test_policy_refusals_are_not_worth_asking_about():
    judge = ProgrammingIntentArbitrator()
    for marker in _POLICY_REFUSAL_MARKERS:
        assert judge.arbitrate(_evidence(error=f"rejected: {marker}")) is None


def test_long_arguments_are_previewed_not_truncated_silently():
    message = ProgrammingIntentArbitrator().arbitrate(_evidence(
        arguments={"code": "x" * 600}))
    assert message is not None
    assert "..." in message
    assert len(message) < 3000


def test_long_tool_errors_are_bounded_in_the_question():
    message = ProgrammingIntentArbitrator().arbitrate(_evidence(
        error="x" * 600))
    assert message is not None
    assert "x" * 500 + "..." in message
    assert "x" * 501 not in message


def test_arbitrate_non_final_drops_terminal_claims():
    prompt = ProgrammingIntentArbitrator().arbitrate(
        _evidence(attempt=1, attempts_allowed=2)
    )
    assert prompt is not None
    assert prompt.count("direction check 1/2") == 1
    assert "it will not be asked again after this" not in prompt
    assert "and ends the run" not in prompt


def test_arbitrate_final_keeps_terminal_claims():
    prompt = ProgrammingIntentArbitrator().arbitrate(
        _evidence(attempt=2, attempts_allowed=2)
    )
    assert prompt is not None
    assert prompt.count("direction check 2/2") == 1
    assert prompt.count("it will not be asked again after this") == 1
    assert prompt.count("and ends the run") == 1
