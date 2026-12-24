"""End-to-end event semantics using a network-free model."""
import json

from oi_core import AgentRuntime, SkillCard, SkillStep, select_skill_cards, select_skills
from oi_core.contracts import ModelResponse, ToolCall, ToolHookDecision
from oi_core.engine import RuntimeHooks
from oi_core.observability.probes import message_shape
from oi_core.policy import AllowAllPolicy
from oi_core.storage import SQLiteRuntimeStore


class Script:
    output_token_limit = 200

    def __init__(self, *batches):
        self.responses = list(batches)
        self.views = []

    def complete(self, messages):
        self.views.append(list(messages))
        calls = self.responses.pop(0) if self.responses else ()
        text = "" if calls else "OK"
        return ModelResponse(text=text, tool_calls=calls,
                             history_items=({"role": "assistant", "content": text},))

    def complete_with_context(self, messages, request_context):
        return self.complete(messages)

    def format_tool_results(self, results):
        return [{"role": "tool", "tool_call_id": r.call_id, "content": r.status}
                for r in results]

    def estimate_request_tokens(self, messages, output_tokens=0):
        return sum(len(str(m.get("content"))) for m in messages) + output_tokens


class Executor:
    def __init__(self):
        self.calls = []

    def execute(self, call):
        self.calls.append(call.id)
        return "read"


def _run(tmp_path, cards, *batches, hooks=None, **options):
    adapter, tools = Script(*batches), Executor()
    history = [{"role": "system", "content": "base"}, {"role": "user", "content": "go"}]
    store = SQLiteRuntimeStore(tmp_path / "check.db")
    try:
        store.create_session("s", {})
        rt = AgentRuntime(adapter, tools, history, journal=store, session_id="s",
                          policy=AllowAllPolicy(), max_turns=5, hooks=hooks,
                          skills=cards, **options)
        result = rt.run()
        assert result.status.value == "completed", result.error
        return adapter, tools, result, store.list_events("s")
    finally:
        store.close()


def _pick(events, name):
    return [e["payload"] for e in events if e["kind"] == name]


def test_inline_card_and_final_evidence(tmp_path):
    card = SkillCard("label", "unique-instruction", (SkillStep("format", "answer", "OK"),))
    adapter, _, result, events = _run(tmp_path, [card], context_window_tokens=4096)
    assert "unique-instruction" in adapter.views[0][0]["content"]
    assert "unique-instruction" not in str(result.messages) + str(events)
    assert _pick(events, "skill_selected")[0]["digest"] == card.digest
    assert _pick(events, "skill_injected")[0]["state"] == "full"
    assert _pick(events, "skill_evaluated")[0]["matches"] == ["format"]
    assert not _pick(events, "tool_started")


def test_card_truncation_and_parallel_read_evidence(tmp_path):
    cards = [SkillCard("one", "a"*3000), SkillCard("two", "b"*2995+"TRAIL")]
    calls = tuple(ToolCall(f"c{i}", "read_file", {"path": f"{i}.txt"}) for i in range(2))
    model, _, _, events = _run(tmp_path, cards, calls, event_batch_size=8)
    assert len(model.views) == 2
    assert all("TRAIL" not in v[0]["content"] for v in model.views)
    assert [p["state"] for p in _pick(events, "skill_injected")] == ["full", "partial"]*2
    assert len({p["object_id"] for p in _pick(events, "tool_dispatched")}) == 2


def test_refused_is_not_dispatch(tmp_path):
    hooks = RuntimeHooks(before_tool=lambda ctx: ToolHookDecision(False, "test"))
    _, tools, _, events = _run(tmp_path, [SkillCard("label", "check")],
                               (ToolCall("c", "read_file", {"path": "demo.txt"}),), hooks=hooks)
    assert not tools.calls and not _pick(events, "tool_dispatched")
    assert _pick(events, "tool_completed")[0]["status"] == "rejected"


def test_embedded_presence_is_checked_each_turn(tmp_path):
    hooks = RuntimeHooks(after_results=lambda history: history[0].update(content="changed"))
    card = SkillCard("x", "base", embedded=True)
    _, _, _, events = _run(tmp_path, [card],
                            (ToolCall("c", "read_file", {"path": "demo.txt"}),), hooks=hooks)
    assert [p["present"] for p in _pick(events, "skill_injected")] == [True, False]
    assert _pick(events, "skill_context_changed")[0]["previous"] == "full"


def test_no_cards_no_new_events(tmp_path):
    _, _, _, events = _run(tmp_path, [])
    assert not any(e["kind"].startswith("skill_") for e in events)


def test_later_system_message_changes_digest():
    def shape(t):
        return message_shape([{"role": "system", "content": text} for text in ("base", t)])
    assert shape("A")["system_sha256"] != shape("B")["system_sha256"]


def test_legacy_selection_and_bad_steps(tmp_path):
    folder = tmp_path / "label"
    folder.mkdir()
    f = folder / "SKILL.md"
    task = {"challenge": {"description": "label"}}
    for steps, invalid in [([{"id": "x", "answer": "yes"}], False),
                           ([{"id": "x", "tool": ""}], True), ({}, True)]:
        f.write_text("---\noi_steps: " + json.dumps(steps) + "\n---\n" + "t"*3500)
        assert select_skills(task, tmp_path) == [("label", "t"*3000)]
        card = select_skill_cards(task, tmp_path)[0]
        assert len(card.body) == 3500 and card.invalid_steps is invalid


def test_micro_compaction_preserves_card_in_one_request_only():
    history = [{"role":"system", "content":"base"}, {"role":"user", "content":"test"}]
    for i in range(6):
        history.extend([{"role":"assistant", "content":"step"},
                        {"role":"tool", "tool_call_id":str(i), "content":"x" * 200}])
    events = []
    adapter = Script()
    run = AgentRuntime(adapter, Executor(), history, policy=AllowAllPolicy(), max_turns=2,
                       skills=[SkillCard("report", "transient-label")],
                       hooks=RuntimeHooks(on_event=events.append),
                       micro_compact_min_chars=1, micro_compact_keep_recent=4)
    result = run.run()
    proof = next(e.payload for e in events if e.kind == "skill_injected")
    assert proof["compacted"] and proof["present"]
    assert str(adapter.views).count("transient-label") == 1
    assert "transient-label" not in str(result.messages)


def test_no_injected_event_when_window_blocks_request():
    adapter, events = Script(), []
    run = AgentRuntime(adapter, Executor(), [{"role":"user", "content":"task"}],
                       policy=AllowAllPolicy(), max_turns=1, context_window_tokens=1024,
                       skills=[SkillCard("report", "x" * 2500)],
                       hooks=RuntimeHooks(on_event=events.append))
    run.run()
    assert not adapter.views
    assert any(e.kind == "skill_selected" for e in events)
    assert not any(e.kind == "skill_injected" for e in events)
