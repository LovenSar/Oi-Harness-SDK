// LedgerIntegrity: 运行账本热表/归档表之间的引用完整性。
//
// 建模依据（oi_core/storage/_core.py 建表语句、storage/archive.py 搬运事务）：
//   messages                 <-> messages_archive          PK(session_id, ordinal)
//   events                   <-> events_archive            PK(session_id, sequence)
//   tool_invocations         <-> tool_invocations_archive PK(run_id, call_id)
//   checkpoints              存 state_json（含 message_position 与调用 id 引用）
//
// 归档纪律（archive.py）：归档先写归档表、计数核对通过后再删热表；
// 事件与调用归档前置是所属 run 已有结果应用标记；未完成调用不进归档表。
//
// 本模型只做关系完整性检查，不覆盖高效性。

module LedgerIntegrity

abstract sig Pk {}

// ---------- 消息：逻辑行 m，热表副本 hot，归档副本 archived ----------

sig Message {
    hot: lone MessageHot,
    archived: lone MessageArchive
}
sig MessageHot { ord: Int }
sig MessageArchive { ord: Int }

// ---------- 事件 ----------

sig Event {
    hot: lone EventHot,
    archived: lone EventArchive
}
sig EventHot { sequence: Int }
sig EventArchive { sequence: Int }

// ---------- 调用 ----------

sig CallKey {}

enum InvState {
    prepared, running, executed,
    unknown, unknown_result_committed,
    not_started, result_committed
}

// 未完成 / 副作用未决：只允许留在热表。
fun Unfinished: set InvState {
    prepared + running + unknown + unknown_result_committed + not_started
}

sig InvocationHot {
    key: CallKey,
    state: InvState
}
sig InvocationArchive { key: CallKey }

// ---------- checkpoint ----------

sig Checkpoint {
    position: Int,
    ref: lone CallKey
}

// ---------- 事实：建表与归档事务强制的不变式 ----------

fact messagePartition {
    // 每条逻辑消息恰有一份副本：在热表或归档表，不同时存在。
    all m: Message | some m.hot or some m.archived
    no m: Message | some m.hot and some m.archived
}

fact messagePkDisjoint {
    // 同一主键不能同时出现在热表与归档表。
    no h: MessageHot, a: MessageArchive | h.ord = a.ord
}

fact eventPartition {
    all e: Event | some e.hot or some e.archived
    no e: Event | some e.hot and some e.archived
}

fact eventPkDisjoint {
    no h: EventHot, a: EventArchive | h.sequence = a.sequence
}

fact checkpointPositionBound {
    // checkpoint 的 message_position（已落盘条数口径）不超过热表条数。
    all c: Checkpoint | c.position >= 0 and c.position <= #MessageHot
}

fact invocationPkDisjoint {
    no h: InvocationHot, a: InvocationArchive | h.key = a.key
}

fact unfinishedOnlyHot {
    // 未完成调用只存在于 tool_invocations；归档键对应的调用必须已落账。
    all h: InvocationHot |
        h.state in Unfinished =>
            no a: InvocationArchive | a.key = h.key
    all a: InvocationArchive |
        some h: InvocationHot | h.key = a.key and h.state not in Unfinished
}

fact checkpointRefResolvable {
    // checkpoint 只存调用 id 引用；该 id 在调用账（热表或归档冷副本）可解析。
    all c: Checkpoint |
        no c.ref or
        (some h: InvocationHot | h.key = c.ref) or
        (some a: InvocationArchive | a.key = c.ref)
}

// ---------- 断言：找“存在一组对象违反约束”的反例 ----------

assert messageOneCopy {
    all m: Message | (some m.hot) <=> (no m.archived)
}

assert messageNoLoss {
    all m: Message | some m.hot or some m.archived
}

assert messagePkNotShared {
    no h: MessageHot, a: MessageArchive | h.ord = a.ord
}

assert checkpointPositionWithinHot {
    all c: Checkpoint | c.position <= #MessageHot
}

assert invocationPkNotShared {
    no h: InvocationHot, a: InvocationArchive | h.key = a.key
}

assert unfinishedNotArchived {
    all h: InvocationHot |
        h.state in Unfinished =>
            no a: InvocationArchive | a.key = h.key
}

assert checkpointReferenceResolves {
    all c: Checkpoint |
        no c.ref or
        (some h: InvocationHot | h.key = c.ref) or
        (some a: InvocationArchive | a.key = c.ref)
}

check messageOneCopy for 5
check messageNoLoss for 5
check messagePkNotShared for 5
check checkpointPositionWithinHot for 5
check invocationPkNotShared for 5
check unfinishedNotArchived for 5
check checkpointReferenceResolves for 5
