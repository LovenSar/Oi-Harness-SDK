// SkillCardProvenance: D3 经验卡来源与适用条件的关系完整性。
//
// 建模依据（tools/trace2skill.py）：
//   cluster()        同一靶场重复踩坑只算一条（按 target 去重）
//   gate()           至少 3 个不同靶场命中才候选
//   rule_validate()  targets/sources >= 3、适用与不适用条件非空
//   write_incoming() 写盘前再校验一次，validation 未过 0 入库
//
// 分工：抽取与归类的纯函数性质由 harness/verification/tests/test_trace2skill.py 的 Hypothesis 覆盖；
// 本模型只回答"一组卡片能不能同时满足来源与条件约束"，不覆盖文本解析。
// UNSAT 表示规则集内不存在反例，不等于实现正确。

module SkillCardProvenance

sig Target {}

sig Observation {
    target: one Target
}

sig Applicability {}

sig Card {
    sources: some Observation,
    applies: lone Applicability
}

// ---------- 入库规则（build_cards + rule_validate 的领域校验） ----------

// I4a：一张卡至少引用 3 个不同靶场的观察。同一靶场重复观察靠集合语义去重。
fact GatedCards {
    all c: Card | #(c.sources.target) >= 3
}

// I4b：每张卡必须写适用条件，否则召回方无从判断边界。
fact CardDeclaresApplicability {
    all c: Card | some c.applies
}

// I4c：卡的每个来源必须指向一条存在的观察，不允许悬空引用。
fact SourcesResolve {
    all c: Card | c.sources in Observation
}

// ---------- 断言：找“存在一张卡违反约束”的反例 ----------

// I4a：不存在引用少于 3 个不同靶场的卡。
assert NoUndersourcedCard {
    all c: Card | #(c.sources.target) >= 3
}

// I4b：不存在没有适用条件的卡。
assert NoCardWithoutApplicability {
    all c: Card | some c.applies
}

// I4c：不存在来源悬空的卡。
assert NoDanglingSource {
    all c: Card | c.sources in Observation
}

// 非空可达：恰好 3 个不同靶场、带适用条件的卡存在，排除空模型放水。
pred CompliantSample {
    some c: Card | #(c.sources.target) = 3 and some c.applies
}

check NoUndersourcedCard for 5
check NoCardWithoutApplicability for 5
check NoDanglingSource for 5
run CompliantSample for 5
