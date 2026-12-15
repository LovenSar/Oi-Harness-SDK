// TargetRegistry: D4 I5a 的寻址契约关系完整性。
//
// 建模依据（adapters/awd/）：
//   targets.py     normalize_target_id 的形状校验、Target 的 host/port 校验、
//                  TargetRegistry 的唯一 id 与 resolve 未命中拒绝
//   primitives.py  http_request/remote_exec/submit_flag 的签名里只有 target_id，
//                  path 必须是相对路径、argv 必须是列表
//
// 分工：随机输入与恶意 host 串的拒绝率由 harness/verification/tests/test_awd_primitives.py 的
// Hypothesis 覆盖；本模型只回答"一组调用能不能同时不经过注册表"。
// UNSAT 表示规则集内不存在反例，不等于实现正确；I5b（部署兜底）不在本模型内。

module TargetRegistry

sig TargetId {}
sig Host {}
sig Port {}

sig Target {
    id: one TargetId,
    host: one Host,
    port: one Port
}

sig Call {
    target: lone Target,
    rawHost: lone Host,
    rawArgvString: lone Host
}

// ---------- 原语规则（targets.py + primitives.py 的领域校验） ----------

// 同一 id 只能解析到一台靶机，重复注册必须失败。
fact TargetIdsUnique {
    all disj a, b: Target | a.id != b.id
}

// 调用不携带任意 host：host 只能由 target 解析得到。
fact NoRawHostArgument {
    no rawHost
}

// 调用不携带 shell 字符串：argv 是列表，不是一整条命令。
fact NoRawShellString {
    no rawArgvString
}

// 每个调用都解析到注册表里的靶机，未命中即拒绝。
fact EveryCallResolves {
    all c: Call | some c.target
}

// ---------- 断言：找“存在一次调用绕过注册表”的反例 ----------

// I5a：不存在携带裸 host 的调用。
assert NoCallCarriesHost {
    no rawHost
}

// I5a：不存在携带 shell 拼接串的调用。
assert NoCallCarriesShellString {
    no rawArgvString
}

// I5a：不存在未解析到注册靶机的调用。
assert NoUnresolvedCall {
    all c: Call | some c.target
}

// I5a：同一 id 不允许解析到两台靶机（重复注册会歧义）。
assert TargetIdsResolveUniquely {
    all disj a, b: Target | a.id != b.id
}

// 非空可达：两台靶机、一次解析成功的调用，排除空模型放水。
pred CompliantSample {
    #Target = 2 and some c: Call | some c.target
}

check NoCallCarriesHost for 5
check NoCallCarriesShellString for 5
check NoUnresolvedCall for 5
check TargetIdsResolveUniquely for 5
run CompliantSample for 5
