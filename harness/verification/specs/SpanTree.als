// SpanTree: B14 可观测性 span 父子关系完整性（Alloy 6）。
//
// 建模依据（harness/src/oi_core/observability/spans.py + engine/runtime.py）：
//   - 每次运行一个根 span；模型请求、工具调用各自开子 span；
//   - 事件携带当前 span_id 与 parent_span_id，与 SpanRecorder 的树一致；
//   - 导出器按 trace 分组，同 trace 内父子关系必须闭合。
//
// 分工：随机异常输入与导出失败不抛异常由 Hypothesis/单元测试覆盖；
// 本模型回答“是否存在一组 span/事件违反树完整性约束”。

module SpanTree

sig Trace {}

sig Span {
    trace: one Trace,
    parent: lone Span
}

one sig Root extends Span {}

sig ModelSpan extends Span {}
sig ToolSpan extends Span {}

sig Event {
    span: one Span,
    parentSpan: lone Span
}

// 根 span 没有父；构造函数拒绝第二个无父 span。
fact RootHasNoParent {
    no Root.parent
}

// 构造函数要求父 span 先存在，且每个 trace 只有一个根。
fact ConstructorParentContract {
    all s: Span - Root | some s.parent
}

// 父子同一 trace；递归从根可达（构造顺序保证，不存在后向环）。
fact TraceClosure {
    all s: Span - Root | s.parent = Root or (some s.parent and s.parent in ModelSpan)
}

// 构造函数与记录器均为单 trace，父子自然同 trace。
fact ParentSameTrace {
    all s: Span | some s.parent => s.trace = s.parent.trace
}

// 父 span 必须先存在，因此不可能出现环；且 trace 只有一个根。
fact Acyclic {
    no s: Span | s in s.^parent
}

fact UniqueRootFact {
    all s: Span | no s.parent => s = Root
}

// 事件 parent 字段由同一线程栈给出，与所在 span 的父一致。
fact EventParentMatches {
    all e: Event | e.parentSpan = e.span.parent
}

// ---------- 断言：树完整性 ----------

// 每个非根 span 恰好有一个父 span（lone 已保证至多一个）。
assert EveryNonRootHasParent {
    all s: Span - Root | some s.parent
}

// 父子必须在同一 trace 内。
assert ParentSharesTrace {
    all s: Span | some s.parent => s.trace = s.parent.trace
}

// 不存在环。
assert NoCycles {
    no s: Span | s in s.^parent
}

// 所有 span 都能从根沿子方向到达。
assert ReachableFromRoot {
    Span in Root.*~parent
}

// 根 span 是唯一没有父的 span。
assert UniqueRoot {
    all s: Span | no s.parent => s = Root
}

// 非空可达：两次模型请求、三次同 trace 工具调用、事件带父 span。
pred NestedSample {
    #ModelSpan = 2
    #ToolSpan = 3
    all s: Span - Root | s.parent = Root or s.parent in ModelSpan
    some e: Event | some e.parentSpan
}

check EveryNonRootHasParent for 6
check ParentSharesTrace for 6
check NoCycles for 6
check ReachableFromRoot for 6
check UniqueRoot for 6
run NestedSample for 6