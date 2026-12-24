"""Replay the actual SQLite event order, including tool refusals and reused IDs."""
from oi_core import SkillCard, SkillStep
from oi_core.contracts import ToolCall, ToolHookDecision
from oi_core.engine import RuntimeHooks
from oi_core.observability.skill_projection import attach_skills
from oi_core.storage import SQLiteRuntimeStore
from harness.tools.local_chat_trace import session_trajectory
from test_skill_events import _run

STEPS = (SkillStep("first", "read", "a.txt"), SkillStep("second", "read", "b.txt"),
         SkillStep("reply", "answer", "OK"))
CARD = SkillCard("report", "instructions", STEPS)


def read(cid, path):
    return ToolCall(cid, "read_file", {"path": path})


def view(tmp_path, *calls, cards=(CARD,), **kw):
    _run(tmp_path, cards, *((c,) for c in calls), **kw)
    db = SQLiteRuntimeStore(tmp_path / "check.db")
    try:
        return session_trajectory(db, "s")["runs"][0]
    finally:
        db.close()


def test_repeated_objects_and_ordered_depth(tmp_path):
    run = view(tmp_path, read("1", "./a.txt"), read("2", "a.txt"), read("3", "b.txt"))
    s = run["skills"][0]
    assert s["depth"] == s["covered"] == s["total"] == 3
    assert [step["turn"] for step in s["steps"]] == [1, 3, 4]
    assert s["scope"]["succeeded"] == 3 and s["scope"]["object_count"] == 2
    assert s["scope"]["objects"][0]["count"] == 2
    assert s["active_turns"] == 4 and all(t["skills"] for t in run["turns"])
    assert run["turns"][0]["tools"][0]["dispatched"]


def test_missing_middle_does_not_inflate_depth(tmp_path):
    hook = RuntimeHooks(before_tool=lambda ctx: ToolHookDecision(ctx.arguments["path"] != "b.txt", "fixture"))
    s = view(tmp_path, read("1", "a.txt"), read("2", "b.txt"), hooks=hook)["skills"][0]
    assert s["depth"] == 1 and s["coverage"] == 2/3
    assert s["steps"][-1]["status"] == "out_of_order"
    assert s["scope"]["first_exception"]["rejected"]["call_id"] == "2"
    assert s["scope"]["objects"][0]["call_id"] == "1"
    assert [s["scope"][k] for k in ("requested", "dispatched", "succeeded", "rejected")] == [2, 1, 1, 1]


def test_wrong_order_requires_new_evidence(tmp_path):
    s = view(tmp_path, read("1", "b.txt"), read("2", "a.txt"))["skills"][0]
    assert s["depth"] == 1 and s["covered"] == 3


def test_one_event_cannot_satisfy_two_steps(tmp_path):
    card = SkillCard("copy", "rule", (SkillStep("a", "answer", "OK"), SkillStep("b", "contains", "O")))
    s = view(tmp_path, cards=[card])["skills"][0]
    assert s["depth"] == s["covered"] == 1


def test_shared_calls_count_once_and_undefined_depth(tmp_path):
    run = view(tmp_path, read("a", "a.txt"), cards=[CARD, SkillCard("x", "z"*4000)])
    a, b = run["skills"]
    assert run["shared_scope"]["read"] == 1 and a["steps"][0]["shared"]
    assert a["scope"]["requested"] == b["scope"]["requested"] == 0
    assert b["depth"] is b["coverage"] is None and b["partial"] == 2


def test_inactive_turn_has_no_evidence(tmp_path):
    card = SkillCard("embedded", "not in system", STEPS, embedded=True)
    s = view(tmp_path, read("a", "a.txt"), cards=[card])["skills"][0]
    assert s["depth"] == 0 and s["absent"] == 2 and s["scope"]["requested"] == 0


def test_unconfirmed_call_excluded(tmp_path):
    run = view(tmp_path, read("a", "a.txt"))
    db = SQLiteRuntimeStore(tmp_path / "check.db")
    events = db.list_events("s")
    db.close()
    for e in events:
        if e["kind"] == "tool_completed":
            e["payload"]["side_effect_unknown"] = True
    attach_skills([run], events)
    s = run["skills"][0]
    assert s["depth"] == 0 and s["scope"]["unknown"] == 1 and s["scope"]["read"] == 0


def test_legacy_runs(tmp_path):
    run = view(tmp_path, cards=[])
    assert run["skills"] == run["turns"][0]["skills"] == []


def test_read_and_write_same_path_count_once(tmp_path):
    from harness.tools.web_chat.server import WEB_TOOL_SPECS
    s = view(tmp_path, read("1", "a.txt"),
             ToolCall("2", "write_file", {"path": "a.txt", "content": "demo"}),
             ToolCall("3", "list_dir", {"path": "folder"}),
             tool_specs=WEB_TOOL_SPECS)["skills"][0]
    scope = s["scope"]
    assert scope["object_count"] == 2 and scope["succeeded"] == 3
    assert scope["read"] == scope["write"] == scope["list"] == 1


def test_replaced_target_counts_only_actual_arguments(tmp_path):
    hook = RuntimeHooks(before_tool=lambda ctx: ToolHookDecision(True, arguments={"path":"b.txt"}))
    s = view(tmp_path, read("1", "a.txt"), hooks=hook)["skills"][0]
    assert s["scope"]["objects"][0]["name"] == "b.txt"
    assert s["depth"] == 0 and s["covered"] == 2
