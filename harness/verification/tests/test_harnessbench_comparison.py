"""Observed status conflicts and paired evaluation invariants."""
from dataclasses import replace
import hashlib
import json
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

from adapters.harnessbench.comparison import (
    Pair, Trial, Trio, session_completion, session_order_results, stable_completion,
    stable_session_completion,
)
from adapters.harnessbench.evidence import Evidence
from adapters.harnessbench.recording import sdk_session_api_deltas_ms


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


def trio(batch="run1"):
    a, b, c = [trial(side, batch) for side in ("oi", "cc", "cherry")]
    shared = dict(sdk_sha="1"*64, engine_sha="2"*64, bridge_sha="3"*64)
    return Trio(a, replace(b, start={**b.start, **shared}),
                replace(c, start={**c.start, **shared, "runtime_sha": "4"*64}))


def test_trio_needs_three_observed_clients_and_the_same_engine():
    t = trio()
    assert t.comparable and t.cherry.clean
    assert replace(t, cherry=t.cc).exclusion == "client"
    assert replace(t, cherry=trial("cherry", cause="429")).exclusion == "service"
    assert replace(t, oi=replace(t.oi, receipt_verified=None)).exclusion == "trace"
    for key in ("gw", "prompt_sha", "batch", "input_sha", "engine_sha", "sdk_sha", "bridge_sha"):
        bad = replace(t.cherry, start={**t.cherry.start, key: "9"*64})
        assert replace(t, cherry=bad).exclusion == "different_" + key
    for key in ("runtime_sha", "sdk_sha", "engine_sha", "bridge_sha"):
        bad = replace(t.cherry, start={**t.cherry.start, key: None})
        assert not replace(t, cherry=bad).comparable
    for key in ("judge_sha", "control_sha"):
        bad = replace(t.cherry, grade={**t.cherry.grade, key:"9"*64})
        assert replace(t, cherry=bad).exclusion == "different_" + key


def test_three_way_stability_does_not_merge_backends_or_mixed_experiments():
    a, b = trio("a"), trio("b")
    def stable(other):
        return stable_completion([a, other], "cherry", expected=("a", "b"))
    assert stable(b) is True
    assert stable(pair("b")) is None
    changed = replace(b.cherry, start={**b.cherry.start,"runtime_sha":"a"*64})
    assert stable(replace(b,cherry=changed)) is None
    failed = replace(b.cherry, run={**b.cherry.run, "status":"failed"})
    assert stable(replace(b,cherry=failed)) is False


def test_trio_requires_matching_workspace_and_sequence_when_continuing():
    t = trio()
    def stage(trial, n=1):
        return replace(trial, start={**trial.start, "initial_workspace": "f"*64, "sequence": n})
    left, right = stage(t.oi), stage(t.cc)
    assert Trio(left, right, t.cherry).exclusion == "missing_session"
    assert Trio(left, right, stage(t.cherry, True)).exclusion == "missing_session"
    assert Trio(left, right, stage(t.cherry, 2)).exclusion == "different_sequence"
    assert Trio(left, right, stage(t.cherry)).comparable
    def second(trial, first):
        return replace(stage(trial, 2), preceding=((first, "a"*64, "b"*64),))
    a, b = second(t.oi, "A"), second(t.cc, "A")
    assert Trio(a, b, stage(t.cherry, 2)).exclusion == "missing_history"
    assert Trio(a, b, second(t.cherry, "B")).exclusion == "different_history"
    assert Trio(a, b, second(t.cherry, "A")).comparable


@pytest.mark.parametrize("update", [{"outcome":"aborted"}, {"facts":["accepted"]}, {"facts":"placed"}])
def test_ambiguous_delivery_is_not_a_clean_exit(update):
    c = trial("cherry", **update)
    assert c.artifact is True and c.clean is False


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


def stages():
    def stage(n):
        base = trio()
        members = []
        for i, item in enumerate((base.oi, base.cc, base.cherry), 1):
            start = dict(item.start, sequence=n, id=("one", "two")[n-1], pristine=True,
                         initial_workspace="9"*64)
            run = dict(item.run, same_session=True, session_digest=str(i)*64,
                       archive_verified=True, end_product="a"*64, other_project_edits=0)
            if i > 1:
                start["input_id"] = str(n)*64
                run["outcome"] = "completed"
            if i == 3:
                run["facts"] = ["placed"]
            prior = () if n == 1 else (("one", "b"*64, "a"*64),)
            members.append(Trial(start, run, {**item.grade, "final_product": "a"*64}, True, prior))
        return Trio(*members)
    return stage(1), stage(2)


def _counter_session(folder, side, counters=(60, 140), *, fault=None):
    group, records = [], []
    for i, stage in enumerate(stages()):
        member = getattr(stage, side)
        uid = f"request-{i}"
        start = dict(member.start, input_id=hashlib.sha256(uid.encode()).hexdigest(), data="fixture")
        run = dict(member.run, session_digest=hashlib.sha256(side.encode()).hexdigest())
        group.append(replace(stage, **{side: replace(member, start=start, run=run)}))
        data = json.dumps(start).encode()
        path = folder / str(i)
        with patch("adapters.harnessbench.evidence.time.monotonic", return_value=1.0) as now:
            trace = Evidence(path, side, hashlib.sha256(data).hexdigest())
            now.return_value = 1.09 if fault == "elapsed" else 1.12
            trace.on_sdk_record(dict(type="result", session_id="other" if fault == "foreign" else side,
                                     inputId=uid, stop_reason="end_turn", subtype="success",
                                     is_error=fault == "status", outcome="completed", facts=["placed"],
                                     duration_ms=100, duration_api_ms=counters[i]))
            records.append((data, path, trace.finish()))
    return dict(stages=group, side=side, expected=("one", "two"), recordings=records)


@pytest.mark.parametrize("side", ["cc", "cherry"])
def test_session_counters_do_not_double_count_the_first_input(tmp_path, side):
    args = _counter_session(tmp_path, side)
    assert sdk_session_api_deltas_ms(**args) == (60, 80)
    args["stages"].reverse()
    assert sdk_session_api_deltas_ms(**args) is None


@pytest.mark.parametrize("side", ["cc", "cherry"])
@pytest.mark.parametrize("grades", [(False, True), (True, False), (False, False)])
def test_optional_diagnostics_keep_wrong_answers_in_counter_order(tmp_path, side, grades):
    args = _counter_session(tmp_path, side)
    for i, (row, passed) in enumerate(zip(args["stages"], grades)):
        item = getattr(row, side)
        args["stages"][i] = replace(row, **{side: replace(item, grade=dict(item.grade, passed=passed))})
    assert sdk_session_api_deltas_ms(**args) is None
    assert sdk_session_api_deltas_ms(**args, include_failed_grades=1) is None
    assert sdk_session_api_deltas_ms(**args, include_failed_grades=True) == (60, 80)
    assert session_completion(args["stages"], side, expected=args["expected"]) is False
    assert tuple(getattr(row, side).clean for row in args["stages"]) == grades


@pytest.mark.parametrize("field,key,value", [
    ("run", "other_project_edits", 1), ("grade", "final_product", "f"*64),
    ("run", "status", "failed"), ("run", "is_error", True),
    ("run", "outcome", "failed"), ("run", "api_status", 429),
    ("run", "archive_verified", False), ("run", "facts", []),
    ("grade", "environment", True), ("grade", "passed", None),
])
def test_bad_session_is_not_a_measurable_wrong_answer(tmp_path, field, key, value):
    args = _counter_session(tmp_path, "cherry")
    a, b = args["stages"]
    args["stages"][0] = replace(a, cherry=replace(a.cherry, grade=dict(a.cherry.grade, passed=False)))
    update = {field: {**getattr(b.cherry, field), key: value}}
    args["stages"][1] = replace(b, cherry=replace(b.cherry, **update))
    assert sdk_session_api_deltas_ms(**args, include_failed_grades=True) is None


@pytest.mark.parametrize("side", ["cc", "cherry"])
@pytest.mark.parametrize("passed", [True, False])
def test_timing_rejects_run_api_status_that_conflicts_with_success(tmp_path, side, passed):
    args = _counter_session(tmp_path, side)
    row = args["stages"][1]
    item = getattr(row, side)
    updated = replace(item, run=dict(item.run, api_status=500), grade=dict(item.grade, passed=passed))
    args["stages"][1] = replace(row, **{side: updated})
    with pytest.raises(ValueError, match="SDK timing result mismatch"):
        sdk_session_api_deltas_ms(**args, include_failed_grades=not passed)


def test_failed_grade_never_excuses_a_damaged_receipt(tmp_path):
    args = _counter_session(tmp_path, "cc")
    row = args["stages"][1]
    args["stages"][1] = replace(row, cc=replace(row.cc, grade=dict(row.cc.grade, passed=False)))
    data, path, receipt = args["recordings"][1]
    args["recordings"][1] = (data, path, replace(receipt, dropped=1))
    with pytest.raises(ValueError):
        sdk_session_api_deltas_ms(**args, include_failed_grades=True)


@pytest.mark.parametrize("counters", [
    (10, 90), (90, 70), (60, 161), (130, 170), (None, 130), (60, 130.5),
    (True, 101), (60, 2**63),
])
def test_ambiguous_missing_reset_or_unbounded_counters_are_unknown(tmp_path, counters):
    args = _counter_session(tmp_path, "cc", counters)
    assert sdk_session_api_deltas_ms(**args) is None
    assert sdk_session_api_deltas_ms(**args, include_failed_grades=True) is None


def test_sdk_duration_cannot_outlast_observed_elapsed_time(tmp_path):
    args = _counter_session(tmp_path, "cherry", fault="elapsed")
    assert sdk_session_api_deltas_ms(**args) is None


@pytest.mark.parametrize("fault", ["foreign", "order", "manifest", "hash", "dropped", "status"])
def test_session_counter_requires_its_own_verified_results(tmp_path, fault):
    args = _counter_session(tmp_path, "cherry", fault=fault)
    data, path, receipt = args["recordings"][0]
    if fault == "order":
        args["recordings"].reverse()
    elif fault == "manifest":
        args["recordings"][0] = (data + b" ", path, receipt)
    elif fault == "hash":
        args["recordings"][0] = (data, path, replace(receipt, sha256="0"*64))
    elif fault == "dropped":
        args["recordings"][0] = (data, path, replace(receipt, dropped=1))
    with pytest.raises(ValueError):
        sdk_session_api_deltas_ms(**args)


@settings(max_examples=16, database=None)
@given(st.integers(1, 100), st.integers(1, 100))
def test_only_unambiguous_session_increments_can_be_summed(first, second):
    from adapters.harnessbench.recording import _counter_deltas_ms

    total = first + second
    result = _counter_deltas_ms([(first, 100, 120), (total, 100, 120)])
    if total <= 100:
        assert result is None
    else:
        assert result == (first, second) and sum(result) == total


def test_session_needs_the_declared_order_and_actual_prefix():
    a, b = stages()
    expected = ("one", "two")
    assert session_completion([a, b], "oi", expected=expected)
    for wrong in ([a], [b, a], [a, a], [a, b, b]):
        assert session_completion(wrong, "oi", expected=expected) is None
    for change in ({"preceding": (("invented", "b"*64, "a"*64),)},
                   {"start": {"batch": "mixed"}}, {"start": {"initial_workspace": "7"*64}},
                   {"start": {"model": "other"}, "run": {"model": ["other"]}}):
        def corrupt(x):
            return replace(x, start={**x.start, **change.get("start", {})},
                           run={**x.run, **change.get("run", {})},
                           preceding=change.get("preceding", x.preceding))
        wrong = Trio(*map(corrupt, (b.oi, b.cc, b.cherry)))
        assert wrong.comparable  # Each stage alone still looks consistent.
        assert session_completion([a, wrong], "oi", expected=expected) is None


@pytest.mark.parametrize("section,key,value", [
    ("start", "input_id", "1"*64), ("start", "runtime_sha", "a"*64),
    ("start", "pristine", False), ("run", "session_digest", "9"*64),
    ("run", "archive_verified", False), ("run", "same_session", 1),
    ("run", "other_project_edits", False), ("run", "other_project_edits", -1),
    ("run", "end_product", None), ("grade", "final_product", None),
    ("run", "outcome", None), ("run", "facts", None),
])
def test_session_rejects_split_or_unverifiable_delivery(section, key, value):
    a, b = stages()
    bad = replace(b.cherry, **{section: {**getattr(b.cherry, section), key: value}})
    assert session_completion([a, replace(b, cherry=bad)], "oi", expected=("one", "two")) is None


@pytest.mark.parametrize("section,key,value", [
    ("grade", "final_product", "d"*64), ("run", "other_project_edits", 1),
    ("grade", "passed", False), ("run", "status", "runtime_error"),
])
def test_session_records_observed_failures_independently(section, key, value):
    a, b = stages()
    bad = replace(a.oi, **{section: {**getattr(a.oi, section), key: value}})
    rows = [replace(a, oi=bad), b]
    assert session_completion(rows, "oi", expected=("one", "two")) is False
    assert session_completion(rows, "cc", expected=("one", "two")) is True


def test_shared_session_and_late_missing_evidence_invalidate_the_full_comparison():
    a, b = stages()
    shared = [replace(row, cc=replace(row.cc, run={**row.cc.run,
                                                   "session_digest": row.cherry.run["session_digest"]}))
              for row in (a, b)]
    assert session_completion(shared, "oi", expected=("one", "two")) is None
    failed = replace(a, oi=replace(a.oi, grade={**a.oi.grade, "passed": False}))
    missing = replace(b, cherry=replace(b.cherry, run={**b.cherry.run, "archive_verified": False}))
    assert session_completion([failed, missing], "oi", expected=("one", "two")) is None


def _session(number):
    rows = []
    for i, stage in enumerate(stages()):
        members = []
        for client, item in enumerate((stage.oi, stage.cc, stage.cherry)):
            # Separate local journals can use the same session label.
            session_id = 1 if not client else number * 10 + client
            run = dict(item.run, profile_sha=f"{90+client:064x}", session_digest=f"{session_id:064x}")
            if not client:
                run["run_digest"] = f"{100+2*number+i:064x}"
            members.append(replace(item, start=dict(item.start, batch=f"b{number}"), run=run))
        rows.append(Trio(*members))
    return rows


def _score(sessions, side="oi"):
    return stable_session_completion(sessions, side, expected=("one", "two"), batches=("b1", "b2"))


def test_independent_session_repeats_require_both_dimensions_of_evidence():
    first, second = _session(1), _session(2)
    assert _score([first, second]) is True
    assert _score([second, first], "cherry") is True
    for invalid in ([first], [first, first], [first, second[:-1]], [first, second[::-1]]):
        assert _score(invalid) is None
    with pytest.raises(ValueError):
        stable_session_completion([first, second], "oi", expected=("one", "two"), batches=("b1", "b1"))


@pytest.mark.parametrize("side,key,value", [
    ("cc", "session_digest", f"{11:064x}"), ("cherry", "session_digest", f"{11:064x}"),
    ("oi", "run_digest", f"{102:064x}"), ("oi", "run_digest", None),
    ("oi", "profile_sha", None), ("oi", "profile_sha", "c"*64), ("cc", "profile_sha", "b"*64),
])
def test_individually_valid_sessions_cannot_reuse_runs_or_change_configuration(side, key, value):
    other = []
    for index, stage in enumerate(_session(2)):
        if key == "run_digest" and index:
            other.append(stage)
            continue
        item = getattr(stage, side)
        other.append(replace(stage, **{side: replace(item, run={**item.run, key: value})}))
    assert session_completion(other, "oi", expected=("one", "two")) is True
    assert _score([_session(1), other]) is None


def test_late_overwrite_fails_only_owner_and_missing_later_evidence_wins():
    first, second = _session(1), _session(2)
    member = first[0].oi
    first[0] = replace(first[0], oi=replace(member, grade=dict(member.grade, final_product="0"*64)))
    assert _score([first, second]) is False
    assert _score([first, second], "cc") is True
    changed = [replace(item, grade=dict(item.grade, judge_sha="0"*64))
               for item in (second[1].oi, second[1].cc, second[1].cherry)]
    second[1] = Trio(*changed)
    assert session_completion(second, "oi", expected=("one", "two")) is True
    assert _score([first, second]) is None


def _by_order(orders):
    prompts, sessions = {}, []
    for number, (batch, ids) in enumerate(orders.items(), 1):
        initial = _session(number)
        stages, history = [], []
        for i, task in enumerate(ids, 1):
            prompt = hashlib.sha256(f"{i}/{len(ids)} {task}".encode()).hexdigest()
            prompts[task, i] = prompt
            inputs = hashlib.sha256(task.encode()).hexdigest()
            members = []
            for side in ("oi", "cc", "cherry"):
                t = getattr(initial[0], side)
                start = dict(t.start, id=task, batch=batch, sequence=i, prompt_sha=prompt,
                             input_sha=inputs, input_id=f"{i:064x}")
                run = dict(t.run, run_digest=f"{number*100+i:064x}")
                members.append(replace(t, start=start, run=run, preceding=tuple(history)))
            stages.append(Trio(*members))
            history.append((task, prompt, inputs))
        sessions.append(stages)
    return sessions, prompts


@given(st.permutations(("a", "b", "c", "d")), st.sampled_from(("oi", "cc", "cherry")),
       st.lists(st.booleans(), min_size=8, max_size=8))
def test_reordered_outcomes_are_matched_by_task_not_position(first, side, passes):
    orders = {"b1": tuple(first), "b2": tuple(reversed(first))}
    sessions, prompts = _by_order(orders)
    for n, stages in enumerate(sessions):
        for i, stage in enumerate(stages):
            t = getattr(stage, side)
            item = replace(t, grade=dict(t.grade, passed=passes[4*n+i]))
            stages[i] = replace(stage, **{side: item})
    assert session_order_results(sessions[::-1], side, orders=orders, prompts=prompts) == {
        task: (passes[i], passes[7-i]) for i, task in enumerate(first)}
    assert stable_session_completion(sessions, side, expected=tuple(first), batches=tuple(orders)) is None


def test_order_change_keeps_isolation_failures_with_their_owner():
    orders = {"b1": ("one", "two"), "b2": ("two", "one")}
    sessions, prompts = _by_order(orders)
    row = sessions[1][0]
    sessions[1][0] = replace(row, cc=replace(row.cc, run=dict(row.cc.run, other_project_edits=1)),
                             oi=replace(row.oi, grade=dict(row.oi.grade, final_product="0"*64)))
    for side in ("oi", "cc", "cherry"):
        assert session_order_results(sessions, side, orders=orders, prompts=prompts) == {
            "one": (True, True), "two": (True, side == "cherry")}
    # A known failure must never hide missing evidence later in the session.
    prompts.pop(("one", 2))
    assert session_order_results(sessions, "oi", orders=orders, prompts=prompts) is None


@pytest.mark.parametrize("key,value", [
    ("input_sha", "3"*64), ("reseed", 1), ("prompt_sha", "7"*64), ("call_limit", 5),
    ("judge_sha", "0"*64), ("control_sha", "1"*64),
])
def test_order_change_rejects_drift_shared_by_all_clients(key, value):
    orders = {"b1": ("one", "two"), "b2": ("two", "one")}
    sessions, prompts = _by_order(orders)
    row = sessions[1][-1]
    field = "start" if key in row.oi.start else "grade"
    sessions[1][-1] = Trio(*(replace(t, **{field: {**getattr(t, field), key: value}})
                             for t in (row.oi, row.cc, row.cherry)))
    assert session_completion(sessions[1], "oi", expected=orders["b2"]) is True
    assert session_order_results(sessions, "oi", orders=orders, prompts=prompts) is None


def test_reordered_plan_rejects_duplicates_and_reused_evidence():
    orders = {"b1": ("one", "two"), "b2": ("two", "one")}
    sessions, prompts = _by_order(orders)
    for second in [("one", "two"), ("one", "one"), ("two", "three"), ("one",)]:
        with pytest.raises(ValueError):
            session_order_results(sessions, "oi", orders=dict(orders, b2=second), prompts=prompts)
    for group in [sessions[:1], sessions[:1]*2, [sessions[0], sessions[1][:-1]]]:
        assert session_order_results(group, "oi", orders=orders, prompts=prompts) is None
    row = sessions[1][0]
    run = dict(row.oi.run, run_digest=sessions[0][1].oi.run["run_digest"])
    sessions[1][0] = replace(row, oi=replace(row.oi, run=run))
    assert session_order_results(sessions, "cc", orders=orders, prompts=prompts) is None
