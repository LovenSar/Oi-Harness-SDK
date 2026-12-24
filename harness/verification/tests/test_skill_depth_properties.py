"""Properties of ordered evidence replay with arbitrary skips, repeats and repairs."""
from hypothesis import given, strategies as st

from oi_core.observability.skill_projection import attach_skills


@given(st.lists(st.integers(0, 5), max_size=32))
def test_depth_equals_longest_witnessed_prefix(order):
    ids = [str(i) for i in range(6)]
    run = {"run_id":"run", "turns":[]}
    events = []

    def record(kind, turn_id, **fields):
        events.append({"sequence":len(events), "run_id":"run", "turn_id":turn_id,
                       "kind":kind, "payload":{"skill_id":"s", **fields}})

    record("skill_selected", "", step_ids=ids)
    for i, match in enumerate(order):
        tid = f"t{i}"
        run["turns"].append({"turn_id":tid, "turn":i+1})
        record("skill_injected", tid, state="full", present=True)
        record("tool_started", tid, call_id="c", name="custom")
        record("tool_dispatched", tid, call_id="c", name="custom")
        record("tool_completed", tid, call_id="c", status="completed")
        for duplicate in range(2):
            record("skill_evaluated", tid, matches=[str(match)], evidence="tool", call_id="c")

    attach_skills([run], events)
    card = run["skills"][0]
    # Independent oracle: a prefix is a subsequence iff each element can be
    # found to the right of the previous one.
    def witnessed(length):
        stream = iter(order)
        return all(i in stream for i in range(length))

    assert card["depth"] == max(n for n in range(7) if witnessed(n))
    assert card["depth"] <= card["covered"] == len(set(order)) <= 6
    assert card["scope"]["unmapped"] == len(order)
    assert card["scope"]["object_count"] == 0
