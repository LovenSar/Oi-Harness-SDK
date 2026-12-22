// LifecycleSnapshot: A3 状态模型关系完整性（Alloy 6）。
//
// 建模依据（harness/src/oi_core/contracts.py）：
//   - LifecycleState 显式枚举 15 个状态，_LIFECYCLE_EDGES 定义合法迁移；
//   - RunStateSnapshot 为 frozen 快照：单一 current 状态、version 单调 +1、
//     pending 工具集合只存在于快照值中，next 指向下一张快照。
//
// 分工：frozen 不可变与随机输入序列由 Hypothesis/单元测试覆盖；
// 本模型回答“是否存在一组状态/快照违反关系完整性约束”。

module LifecycleSnapshot

abstract sig State {}

one sig Queued, Preparing, ModelPending, ModelStreaming, ResponseCommitted,
       ToolsPending, WaitingApproval, ToolsRunning, ResultsCommitted,
       Paused, Cancelling, Cancelled, Failed, NeedsReconciliation,
       Completed extends State {}

sig Tool {}

pred Terminal[s: State] {
    s in Cancelled + Failed + Completed
}

// 与 contracts.py::_LIFECYCLE_EDGES 逐条对应。
fun Edge: State -> State {
    Queued -> Preparing +
    Preparing -> (ModelPending + Cancelling + Failed) +
    ModelPending -> (ModelStreaming + Cancelling + Failed) +
    ModelStreaming -> (ResponseCommitted + Cancelling + Failed) +
    ResponseCommitted -> (ToolsPending + Completed + Cancelling + Failed + Paused) +
    ToolsPending -> (WaitingApproval + ToolsRunning + Cancelling + Failed) +
    WaitingApproval -> (ToolsRunning + Cancelling + Failed + Completed) +
    ToolsRunning -> (ResultsCommitted + Cancelling + NeedsReconciliation + Failed) +
    ResultsCommitted -> (ModelPending + Completed + WaitingApproval +
                         NeedsReconciliation + Paused + Failed + Cancelling) +
    Paused -> (Preparing + Cancelling) +
    Cancelling -> Cancelled +
    NeedsReconciliation -> Preparing
}

sig Snapshot {
    current: one State,
    version: one Int,
    pending: set Tool,
    next: lone Snapshot
}

fact VersionNonNegative {
    all s: Snapshot | s.version >= 0
}

fact VersionIncrements {
    all s: Snapshot | some s.next => s.next.version = add[s.version, 1]
}

fact NextFollowsEdge {
    all s: Snapshot | some s.next =>
        s.current -> s.next.current in Edge
}

fact NextAcyclic {
    no s: Snapshot | s in s.^next
}

// ---------- 断言：生命周期关系完整性 ----------

// 每个非终态至少有一条合法出路，不存在死胡同。
assert NonTerminalHasExit {
    all d: State | not Terminal[d] => some e: State | d -> e in Edge
}

// 终态吸收：终态没有任何合法迁移。
assert TerminalAbsorbs {
    all d: State | Terminal[d] => no e: State | d -> e in Edge
}

// Cancelling 只能到 Cancelled，不允许半路跳别的状态。
assert CancellingOnlyToCancelled {
    all e: State | Cancelling -> e in Edge => e = Cancelled
}

// 快照 next 必须遵守合法迁移边。
assert NextRespectsEdge {
    all s: Snapshot | some s.next => s.current -> s.next.current in Edge
}

// 终态之后不允许再有下一张快照。
assert TerminalSnapshotStops {
    all s: Snapshot | Terminal[s.current] => no s.next
}

// 每走一步 version 严格加一。
assert VersionStrictlyIncreases {
    all s: Snapshot | some s.next => s.next.version = add[s.version, 1]
}

// 快照链无环。
assert NoSnapshotCycle {
    no s: Snapshot | s in s.^next
}

// 存在性样本：Queued -> Preparing -> ModelPending -> ModelStreaming，
// 中途携带一个 pending 工具 id 且 version 递增。
pred ProgressSample {
    some s0, s1, s2, s3: Snapshot |
        s0.current = Queued and s0.version = 0 and no s0.pending and s0.next = s1 and
        s1.current = Preparing and s1.version = 1 and s1.next = s2 and
        s2.current = ModelPending and s2.version = 2 and #s2.pending = 1 and
        s2.next = s3 and
        s3.current = ModelStreaming and s3.version = 3 and no s3.next
}

check NonTerminalHasExit for 5 but 5 Int
check TerminalAbsorbs for 5 but 5 Int
check CancellingOnlyToCancelled for 5 but 5 Int
check NextRespectsEdge for 5 but 5 Int
check TerminalSnapshotStops for 5 but 5 Int
check VersionStrictlyIncreases for 5 but 5 Int
check NoSnapshotCycle for 5 but 5 Int
run ProgressSample for 5 but 5 Int