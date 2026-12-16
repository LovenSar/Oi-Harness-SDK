"""Observed status conflicts and paired evaluation invariants."""
from dataclasses import replace

import pytest
from hypothesis import given, settings, strategies as st

from adapters.harnessbench.comparison import Pair, Trial, stable_completion


def trial(side, batch="run1", **updates):
    start = dict(side=side, batch=batch, id="pipeline", gw="local", model="m",
                 input_sha="a" * 64, prompt_sha="b" * 64, reseed=True,
                 turn_limit=None, call_limit=None, task_timeout=None)
    run = dict(status="completed", model=["m"], verified=True)
    run.update(updates)
    return Trial(start, run, dict(passed=True, environment=False, artifact_sha="c" * 64,
                                 judge_sha="d" * 64, control_sha="e" * 64), True)


def pair(batch="run1"):
    return Pair(trial("oi", batch), trial("cc", batch))


def test_cli_success_with_rate_limit_is_not_a_solution():
    cc = trial("cc", status="success", rc=1, cause="rate_limit")
    assert cc.artifact is None and not cc.normal_exit
    assert Pair(trial("oi"), cc).exclusion == "service"
    assert not trial("cc", status="success", rc=1).normal_exit
    assert not trial("cc", status="success", rc=0, is_error=True).normal_exit
    assert trial("cc", status="success", rc=0).normal_exit
    assert trial("oi", api_status=429).clean is None
    assert trial("cc", status="success", rc=0, cause="rate_limited").clean is None
    assert trial("cc", status="success", rc=0, cause="Insufficient Quota").clean is None


def test_missing_status_never_counts_as_a_judged_failure():
    x = trial("oi")
    no_status = replace(x, run={"model": ["m"], "verified": True})
    assert no_status.clean is None
    assert Pair(no_status, trial("cc")).exclusion == "missing_status"


@pytest.mark.parametrize("status", ["runtime_error", "protocol_error", "cancelled", "missing_result"])
def test_valid_artifact_does_not_imply_clean_terminal(status):
    oi = trial("oi", status=status)
    assert oi.artifact and not oi.clean
    assert Pair(oi, trial("cc")).comparable


@pytest.mark.parametrize("field,value", [
    ("model", "other"), ("gw", "other"), ("id", "other"), ("prompt_sha", "c" * 64),
    ("input_sha", "d" * 64), ("turn_limit", 24), ("batch", "run2"), ("reseed", False),
])
def test_reject_mismatched_inputs(field, value):
    x = trial("oi")
    assert not Pair(replace(x, start={**x.start, field: value}), trial("cc")).comparable


def test_reference_and_trace_must_check_out():
    x = trial("oi")
    for grade in [None, {**x.grade, "environment": True}, {**x.grade, "control_sha": "b" * 64},
                  {**x.grade, "judge_sha": "0" * 64}]:
        assert not Pair(replace(x, grade=grade), trial("cc")).comparable
    for flag in (False, None):
        assert Pair(replace(x, receipt_verified=flag), trial("cc")).exclusion == "trace"
    older = [replace(trial(s), run=dict(model=["m"], status="completed"), receipt_verified=None)
             for s in ["oi", "cc"]]
    assert Pair(*older).comparable
    assert not Pair(older[0], trial("cc")).comparable


def test_repeats_require_distinct_complete_rounds_and_all_clean_exits():
    a, b, c = [pair("run" + str(i)) for i in range(3)]
    expected = ("run0", "run1", "run2")
    assert stable_completion([a, b, c], "oi", expected=expected) is True
    assert stable_completion([a, b, b], "oi", expected=expected) is None
    assert stable_completion([a, b], "oi", expected=expected) is None
    assert stable_completion([a, b, pair("run3")], "oi", expected=expected) is None
    types = Pair(*(replace(x, start={**x.start, "reseed": 1}) for x in (c.oi, c.cc)))
    assert stable_completion([a, b, types], "oi", expected=expected) is None
    broken = Pair(trial("oi", "run2", status="runtime_error"), c.cc)
    assert stable_completion([a, b, broken], "oi", expected=expected) is False
    assert stable_completion([a, b, broken], "cc", expected=expected) is True
    changed = Pair(*(replace(x, start={**x.start, "id": "new"}) for x in (c.oi, c.cc)))
    assert stable_completion([a, b, changed], "cc", expected=expected) is None


@given(st.integers(min_value=1))
@settings(max_examples=60, database=None)
def test_nonzero_exit_cannot_count_as_clean(rc):
    assert trial("cc", rc=rc).clean is False
