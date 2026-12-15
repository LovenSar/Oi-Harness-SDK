// EpochFacts: D1 记忆失效机制的关系完整性。
//
// 建模依据（harness/src/adapters/ctf/ctf_router/）：
//   contracts.py  Fact 的 kind/status/epoch/evidence_ref
//   board.py      add_fact 的结论类证据校验、_bump_epoch 的降级与 flag 豁免
//   handoff.py    build_dossier 的 avoid 集按 epoch 过滤
//
// 分工：时序（重置/实例变更与写入交错）由 specs/EpochLifecycle.tla 覆盖；
// 本模型只回答“一组对象能不能同时满足引用与失效约束”，不覆盖并发与持久化。
// UNSAT 表示规则集内不存在反例，不等于实现正确。

module EpochFacts

open util/ordering[Epoch] as E

sig Epoch {}
sig Challenge {}
sig Evidence {}
sig Signature {}

abstract sig Kind {}
one sig FlagCorrect, RuledOut, Confirmed extends Kind {}

abstract sig FactStatus {}
one sig Active, Stale, Reverify extends FactStatus {}

abstract sig IntentState {}
one sig Running, Released extends IntentState {}

sig Fact {
    challenge: one Challenge,
    kind: one Kind,
    status: one FactStatus,
    at: one Epoch,
    evidence: lone Evidence
}

sig Intent {
    signature: one Signature,
    technique: lone Signature,
    at: one Epoch,
    state: one IntentState
}

sig World {
    epoch: one Epoch,
    challenges: some Challenge,
    evidences: set Evidence,
    facts: set Fact,
    intents: set Intent,
    avoid: set Signature
}

// ---------- 写入规则（board.add_fact 的领域校验） ----------

// 结论类 kind 必须带 evidence_ref；flag_correct 是平台回执，不需要本地证据。
fact ConclusionCarriesEvidence {
    all w: World | all f: w.facts |
        f.kind != FlagCorrect => some f.evidence
}

// 写入方不能自报旧 epoch：active 的 fact 一定落在当前 epoch。
fact ActiveFactLandsInCurrentEpoch {
    all w: World | all f: w.facts |
        f.status = Active => f.at = w.epoch
}

// ---------- 失效规则（board._bump_epoch 的降级范围） ----------

// flag_correct 是平台权威事实，epoch 变更不降级。
fact FlagReceiptNeverAged {
    all w: World | all f: w.facts |
        f.kind = FlagCorrect => f.status = Active
}

// avoid 只由当前 epoch 的尝试派生：旧 epoch 的签名与技术不进禁止集。
fact AvoidDerivedFromLiveEpoch {
    all w: World |
        w.avoid = { s: Signature |
                     some i: w.intents |
                         i.at = w.epoch and (i.signature = s or i.technique = s) }
}

// epoch 单调：历史尝试不晚于当前 epoch。
fact IntentsNeverFromFuture {
    all w: World | all i: w.intents |
        i.at in E/prevs[w.epoch] + w.epoch
}

// ---------- 引用完整性 ----------

// fact 挂在 world 自己的 challenge 上。
fact FactChallengeResolves {
    all w: World | all f: w.facts | f.challenge in w.challenges
}

// 证据只能来自 world 自己的证据池。
fact EvidenceResolves {
    all w: World | all f: w.facts | some f.evidence => f.evidence in w.evidences
}

// ---------- 断言：找“存在一组对象违反约束”的反例 ----------

// I1：结论类 fact 的证据必须存在且可回溯。
assert ConclusionHasResolvableEvidence {
    all w: World | all f: w.facts |
        f.kind != FlagCorrect => some f.evidence and f.evidence in w.evidences
}

// I2a：不存在 status=active 且 epoch 早于当前的结论类 fact。
assert NoStaleActiveConclusion {
    all w: World | all f: w.facts |
        f.status = Active and f.kind != FlagCorrect => f.at = w.epoch
}

// I2b：avoid 里每个签名/技术都能由当前 epoch 的尝试解释。
assert AvoidHoldsNoOldEpochRoute {
    all w: World | all s: w.avoid |
        some i: w.intents | i.at = w.epoch and (i.signature = s or i.technique = s)
}

// 非空可达：存在至少一条结论 fact 的合法快照，排除空模型放水。
pred SomeConclusionExists {
    some w: World | some f: w.facts | f.kind != FlagCorrect
}

check ConclusionHasResolvableEvidence for 5
check NoStaleActiveConclusion for 5
check AvoidHoldsNoOldEpochRoute for 5
run SomeConclusionExists for 5
