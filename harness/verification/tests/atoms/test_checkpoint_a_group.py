"""A-group checkpoint atoms: four triggers, stamped position, id-only refs, pruning, E2 order.

Storage cases open a real SQLite store under ``tmp_path``; runtime cases drive a real
AgentRuntime with fakes only. No network, no disk beyond the temp database.
"""
from __future__ import annotations

import pytest

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from oi_core.policy import (CapabilityPolicy, PolicyAction, PolicyDecision,
                            PolicyRequest, arguments_digest)
from oi_core.storage import SQLiteRuntimeStore
from oi_core.tools import ToolEffect, ToolSpec
from adapters.ctf.tools import CTF_TOOL_SPECS

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant, tool_call


_PROBE = ToolSpec("probe", (), ("q",), effect=ToolEffect.WRITE)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "runtime.sqlite3"


class _Policy:
    """Fixed-action policy mirroring the integration atom harness."""

    version = "v1"

    def __init__(self, action: PolicyAction) -> None:
        self.action = action

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        call = request.call
        return PolicyDecision(
            self.action, "v1", "test-rule",
            arguments_sha256=arguments_digest(call),
            workspace=request.workspace, call_id=call.id, tool_name=call.name,
        )


class RecordingJournal(MemoryJournal):
    """In-memory journal that records checkpoint saves and can fail one on demand."""

    def __init__(self, *, fail_save: bool = False) -> None:
        super().__init__()
        self.saves: list[dict] = []
        self.fail_save = fail_save

    def save_checkpoint(self, session_id: str, run_id: str, state: dict) -> int:
        if self.fail_save:
            raise OSError("checkpoint disk full")
        self.saves.append({"session_id": session_id, "run_id": run_id, "state": dict(state)})
        return len(self.saves)


def _tool_response(call_id: str = "c1", name: str = "probe") -> ModelResponse:
    return ModelResponse(
        text="go",
        tool_calls=(ToolCall(id=call_id, name=name, arguments={"q": "x"}),),
        history_items=({"role": "assistant", "content": "go"},),
    )


def _build(model, *, journal=None, policy=None, max_turns: int = 5,
           max_request_attempts=None, max_model_tokens=None):
    from oi_core.engine.runtime import AgentRuntime
    return AgentRuntime(
        model=model,
        tools=FakeTool(),
        messages=[{"role": "user", "content": "hi"}],
        journal=journal,
        policy=policy or _Policy(PolicyAction.ALLOW),
        tool_specs={"probe": _PROBE},
        max_turns=max_turns,
        max_request_attempts=max_request_attempts,
        max_model_tokens=max_model_tokens,
    )


# ── 存储层：位置盖章、只存 id、版本裁剪、E2 装配 ─────────────────────────────


def test_position_stamped_from_durable_rows(path):
    """A3：position 由库内已落盘条数盖章；内存多出的一条不进位置计数。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    store.append_messages("s1", [{"role": "user", "content": "m1"},
                                  {"role": "user", "content": "m2"},
                                  {"role": "user", "content": "m3"}], run_id="r1")
    try:
        store.save_checkpoint("s1", "r1", {
            "turn": 1, "budget": {"request_attempts": 1, "tokens_used": 10},
            "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        })
        latest = store.load_latest_checkpoint("s1")
        # 库里 4 条（初始 hi + m1..m3）；不按 runtime 内存里的 5 条盖章。
        assert latest["state"]["message_position"] == 4
    finally:
        store.close()


def test_checkpoint_stores_only_id_references(path):
    """A2：三律只存字符串 id，不复制参数/结果等调用明细。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    try:
        store.save_checkpoint("s1", "r1", {
            "turn": 2, "budget": {"request_attempts": 2, "tokens_used": 20},
            "unfinished_calls": ["c1"], "pending_approvals": ["c2"],
            "subtask_refs": ["sub-1"],
        })
        state = store.load_latest_checkpoint("s1")["state"]
        for key in ("unfinished_calls", "pending_approvals", "subtask_refs"):
            assert all(isinstance(item, str) and item for item in state[key])
            assert not any(isinstance(item, dict) for item in state[key])
        assert "arguments" not in state and "result" not in state
    finally:
        store.close()


def test_checkpoint_versions_pruned_to_retention(path):
    """A4：存 60 版只留最近 50；最新版可读且语义正确，旧版被裁掉。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    try:
        for index in range(60):
            store.save_checkpoint("s1", None, {
                "turn": index, "budget": {"request_attempts": index, "tokens_used": index},
                "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
            })
        latest = store.load_latest_checkpoint("s1")
        assert latest["version"] == 60
        assert latest["state"]["turn"] == 59
        count = store._db.execute("SELECT COUNT(*) FROM checkpoints WHERE session_id=?",
                                  ("s1",)).fetchone()[0]
        assert count == 50
        oldest = store._db.execute(
            "SELECT MIN(version) FROM checkpoints WHERE session_id=?", ("s1",)).fetchone()[0]
        assert oldest == 11
    finally:
        store.close()


def test_e2_no_checkpoint_returns_none(path):
    """E2-①②：无快照时恢复装配返回 None，走旧的全量装载通路。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    try:
        assert store.load_latest_checkpoint("s1") is None
        assert store.latest_checkpoint_for_resume("s1") is None
    finally:
        store.close()


def test_e2_checkpoint_carries_turn_budget_position(path):
    """E2：有快照时带出 turn/budget/position 提示供下一轮恢复使用。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    try:
        store.save_checkpoint("s1", "r1", {
            "turn": 7, "budget": {"request_attempts": 4, "tokens_used": 88,
                                   "max_attempts": 10, "max_tokens": 1000},
            "unfinished_calls": ["c9"], "pending_approvals": [], "subtask_refs": [],
        })
        resumed = store.latest_checkpoint_for_resume("s1")
        assert resumed["run_id"] == "r1"
        assert resumed["state"]["turn"] == 7
        assert resumed["state"]["budget"]["tokens_used"] == 88
        assert resumed["state"]["unfinished_calls"] == ["c9"]
    finally:
        store.close()


def test_e2_position_out_of_range_is_clamped(path):
    """E2-⑤：记录位置大于实际落盘条数时夹取到实际值，并置留痕标志。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    try:
        store.save_checkpoint("s1", "r1", {
            "turn": 3, "budget": {"request_attempts": 1, "tokens_used": 5},
            "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        })
        store._db.execute("UPDATE checkpoints SET state_json=json_set("
                          "state_json, '$.message_position', 99) WHERE session_id=?", ("s1",))
        resumed = store.latest_checkpoint_for_resume("s1")
        assert resumed["state"]["message_position"] == 1
        assert resumed["message_count"] == 1
        assert resumed["position_clamped"] is True
    finally:
        store.close()


def test_resume_plan_carries_turn_budget_position(path):
    """E2：可续跑计划带出 turn/预算/position；position 不超落盘条数，reserved 为 0。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    store.append_messages("s1", [{"role": "user", "content": "m1"},
                                  {"role": "user", "content": "m2"}], run_id="r1")
    store.save_checkpoint("s1", "r1", {
        "turn": 7,
        "budget": {"max_attempts": 10, "attempts_used": 4,
                   "max_tokens": 1000, "tokens_used": 88},
        "unfinished_calls": ["c9"], "pending_approvals": [], "subtask_refs": [],
    })
    plan = store.build_resume_plan("s1")
    try:
        assert plan is not None
        assert plan["status"] == "resumable"
        assert plan["turn"] == 7
        assert plan["position"] <= plan["message_count"]
        budget = plan["budget"]
        assert budget.max_attempts == 10
        assert budget.max_tokens == 1000
        assert budget.attempts_used == 4
        assert budget.tokens_used == 88
        assert budget.tokens_reserved == 0
        # checkpoint 里的 id 列表只是提示；调用账为空，未决清单不从 checkpoint 抄。
        assert plan["unfinished_calls"] == []
    finally:
        store.close()


def test_resume_plan_budget_missing_fields_default_zero(path):
    """A4/E2：checkpoint 缺预算字段按 0 折算；上限缺失为不限，reserved 恒为 0。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    store.save_checkpoint("s1", "r1", {
        "turn": 1, "budget": {},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    })
    plan = store.build_resume_plan("s1")
    try:
        assert plan is not None
        budget = plan["budget"]
        assert budget.max_attempts is None
        assert budget.max_tokens is None
        assert budget.attempts_used == 0
        assert budget.tokens_used == 0
        assert budget.tokens_reserved == 0
    finally:
        store.close()


def test_resume_plan_unknown_call_blocks_reconciliation(path):
    """E2-②：调用账存在 running 调用 → needs_reconciliation，不进入续跑通路。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    call = ToolCall("c2", "read_file", {"path": "x"})
    store.commit_model_response(
        "s1", "r1", "t1",
        ModelResponse(text="go", tool_calls=(call,), history_items=()))
    store.start_tool_calls("r1", [call])
    store.save_checkpoint("s1", "r1", {
        "turn": 2, "budget": {}, "unfinished_calls": [],
        "pending_approvals": [], "subtask_refs": [],
    })
    plan = store.build_resume_plan("s1")
    try:
        assert plan["status"] == "needs_reconciliation"
        assert [item["call_id"] for item in plan["unfinished_calls"]] == ["c2"]
    finally:
        store.close()


def test_resume_plan_pending_approval_blocks_waiting_approval(path):
    """E2-②：审批账存在 pending 请求 → waiting_approval，不装配 runtime。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    call = ToolCall("c1", "submit_flag", {"flag": "FLAG{candidate}"})
    store.commit_model_response(
        "s1", "r1", "t1",
        ModelResponse(tool_calls=(call,),
                      history_items=({"role": "assistant",
                                       "tool_call_id": "c1"},)))
    store.start_tool_calls("r1", [call])
    policy = CapabilityPolicy(set(), approval_required={"platform.submit"},
                              workspace="C:/work", version="policy-7")
    decision = policy.authorize(PolicyRequest(
        "s1", "r1", "C:/work", call, CTF_TOOL_SPECS[call.name]))
    store.record_approval_request("s1", "r1", call, decision)
    approval_result = ToolResult(
        "c1", "submit_flag", "Approval required; tool was not executed",
        "approval_required", "explicit approval required")
    store.finish_tool_call("r1", approval_result)
    store.commit_tool_results(
        "s1", "r1", [approval_result],
        [{"role": "tool", "tool_call_id": "c1", "content": approval_result.output}])
    store.finish_run("s1", "r1", "waiting_approval", {"turns": 1})
    store.save_checkpoint("s1", "r1", {
        "turn": 1, "budget": {}, "unfinished_calls": [],
        "pending_approvals": ["c1"], "subtask_refs": [],
    })
    plan = store.build_resume_plan("s1")
    try:
        assert plan["status"] == "waiting_approval"
        assert [item["call_id"] for item in plan["pending_approvals"]] == ["c1"]
    finally:
        store.close()


def test_resume_plan_budget_over_limit_is_clamped(path):
    """脏预算：已用计数超过有限上限时夹到上限，不构造超预算状态、不抛异常。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    store.save_checkpoint("s1", "r1", {
        "turn": 1,
        "budget": {"max_attempts": 3, "attempts_used": 10,
                   "max_tokens": 100, "tokens_used": 500},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    })
    plan = store.build_resume_plan("s1")
    try:
        assert plan is not None
        budget = plan["budget"]
        assert budget.max_attempts == 3
        assert budget.max_tokens == 100
        assert budget.attempts_used == 3
        assert budget.tokens_used == 100
        assert budget.tokens_reserved == 0
    finally:
        store.close()


def test_resume_plan_budget_unlimited_keeps_large_counters(path):
    """不限上限（None）时已用计数原样保留，不夹到 0；reserved 仍为 0。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    store.save_checkpoint("s1", "r1", {
        "turn": 1,
        # 故意不落上限字段；已用计数给非零大值，验证不限流口径不做夹取。
        "budget": {"attempts_used": 10, "tokens_used": 500},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    })
    plan = store.build_resume_plan("s1")
    try:
        assert plan is not None
        budget = plan["budget"]
        assert budget.max_attempts is None
        assert budget.max_tokens is None
        assert budget.attempts_used == 10
        assert budget.tokens_used == 500
        assert budget.tokens_reserved == 0
    finally:
        store.close()


def test_resume_plan_ignores_checkpoint_id_lists_when_ledger_clean(path):
    """E2-③：checkpoint 的 id 列表只是提示；调用账/审批账干净时，plan 不据快照列阻塞项。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    store.save_checkpoint("s1", "r1", {
        "turn": 1, "budget": {},
        "unfinished_calls": ["ghost-call"], "pending_approvals": ["ghost-approval"],
        "subtask_refs": [],
    })
    plan = store.build_resume_plan("s1")
    try:
        assert plan is not None
        assert plan["status"] == "resumable"
        assert plan["unfinished_calls"] == []
        assert plan["pending_approvals"] == []
    finally:
        store.close()


def test_unfinished_call_derived_from_invocations_not_checkpoint(path):
    """E2-③：prepared 调用重启后推导为 not_started，依据是 tool_invocations 状态机。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
    prepared = ToolCall(id="c2", name="read_file", arguments={"path": "x"})
    store.commit_model_response("s1", "r1", "t1",
                                ModelResponse(text="go", tool_calls=(prepared,),
                                              history_items=({"role": "assistant", "content": "go"},)))
    store.close()

    store = SQLiteRuntimeStore(path)
    try:
        store.recover_interrupted("s1")
        invocation = store.get_tool_invocation("r1", "c2")
        assert invocation["state"] == "not_started"
        # 推导结果来自调用账；checkpoint 不保存这条调用的明细。
        assert invocation["result"]["status"] == "not_started"
    finally:
        store.close()


def test_reserved_budget_restored_as_zero():
    """A4：预留额度无恢复接口；重启在途请求不存在，reserved 一律按 0 恢复。"""
    # 模拟 checkpoint 只落已用计数，不落 reserved。
    saved = {"request_attempts": 3, "tokens_used": 40}
    budget = RequestAttemptBudget(10, 1000,
                                  initial_attempts=saved["request_attempts"],
                                  initial_tokens_used=saved["tokens_used"])
    assert budget.attempts_used == 3
    assert budget.tokens_used == 40
    assert budget.tokens_reserved == 0


def test_checkpoint_repeat_save_is_idempotent(path):
    """幂等：重复 save 生成新 version，读取永远最新，恢复语义不随重复写入改变。"""
    store = SQLiteRuntimeStore(path)
    store.create_session("s1", {})
    facts = {
        "turn": 2, "budget": {"request_attempts": 2, "tokens_used": 20},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    }
    try:
        first = store.save_checkpoint("s1", None, dict(facts))
        second = store.save_checkpoint("s1", None, dict(facts))
        assert (first, second) == (1, 2)
        latest = store.load_latest_checkpoint("s1")
        assert latest["version"] == 2
        assert latest["state"]["turn"] == 2
    finally:
        store.close()


# ── 运行时：四个触发点与失败留痕 ───────────────────────────────────────────────


def test_checkpoint_triggers_tool_batch_and_finish():
    """启动边界、工具批完成和 run 结束均落盘；短轮次不触发十轮与审批分支。"""
    journal = RecordingJournal()
    model = FakeModel([_tool_response("c1"), assistant("done")])
    result = _build(model, journal=journal, max_turns=5).run()

    assert result.status is RunStatus.COMPLETED
    by_trigger = {}
    for save in journal.saves:
        by_trigger.setdefault(save["state"]["trigger"], []).append(save)
    started = by_trigger.get("run_started", [])
    assert len(started) == 1
    assert started[0]["state"]["turn"] == 0
    assert started[0]["state"]["budget"] == {
        "request_attempts": 0,
        "tokens_used": 0,
        "max_attempts": None,
        "max_tokens": None,
    }
    assert len(by_trigger.get("tool_batch", [])) == 1
    assert len(by_trigger.get("before_finish", [])) == 1
    assert "turn_interval" not in by_trigger
    assert "before_approval" not in by_trigger


def test_checkpoint_triggers_before_approval():
    """触发点②：进入审批等待前落盘，待审批 id 记入 pending_approvals。"""
    journal = RecordingJournal()
    model = FakeModel([_tool_response("c1")])
    result = _build(model, journal=journal,
                    policy=_Policy(PolicyAction.REQUIRE_APPROVAL), max_turns=5).run()

    assert result.status is RunStatus.WAITING_APPROVAL
    approval_saves = [save for save in journal.saves
                       if save["state"]["trigger"] == "before_approval"
                       and save["state"]["pending_approvals"] == ["c1"]]
    assert len(approval_saves) == 1
    assert any(save["state"]["trigger"] == "before_finish" for save in journal.saves)


def test_run_started_checkpoint_captures_zero_finite_budget():
    """首次请求前的快照记录有限预算和零用量，恢复无需猜测上限。"""
    journal = RecordingJournal()
    model = FakeModel([assistant("done")])
    result = _build(model, journal=journal, max_request_attempts=2,
                    max_model_tokens=100).run()

    assert result.status is RunStatus.COMPLETED
    started = next(save for save in journal.saves
                   if save["state"]["trigger"] == "run_started")
    assert started["state"]["budget"] == {
        "request_attempts": 0,
        "tokens_used": 0,
        "max_attempts": 2,
        "max_tokens": 100,
    }


def test_checkpoint_triggers_every_ten_turns():
    """触发点①：第 10 轮落一次十轮快照；计数恰为一次。"""
    journal = RecordingJournal()
    script = [_tool_response(f"c{i}") for i in range(10)]
    model = FakeModel(script)
    result = _build(model, journal=journal, max_turns=10).run()

    # 第 10 轮后达轮次上限；十轮快照恰好触发一次。
    tenth = [save for save in journal.saves
             if save["state"]["trigger"] == "turn_interval" and save["state"]["turn"] == 10]
    assert len(tenth) == 1
    assert result.status in {RunStatus.MAX_TURNS, RunStatus.COMPLETED}


def test_checkpoint_save_failure_does_not_interrupt_run():
    """失败不静默：save 抛错不中断 run，也不判持久化失败，留独立 checkpoint_failed 事件。"""
    journal = RecordingJournal(fail_save=True)
    model = FakeModel([assistant("done")])
    result = _build(model, journal=journal).run()

    assert result.status is RunStatus.COMPLETED
    failed = [event for event in journal.events if event.kind == "checkpoint_failed"]
    assert len(failed) == 2
    assert {event.payload["trigger"] for event in failed} == {
        "run_started", "before_finish",
    }
    assert all("checkpoint" in event.payload["error"].lower() for event in failed)
