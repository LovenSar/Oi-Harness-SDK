// AdapterContract: adapter / entry point / capability / tool spec / grant 之间的
// 引用完整性与唯一性。
//
// 建模依据：
//   oi_core/adapter_registry.py
//       注册组 "oi_core.adapters"；约定写法为
//       [project.entry-points."oi_core.adapters"]
//       my_domain = "my_domain.adapter:make_adapter"
//       discover_adapters 装载前先查重名，重名即抛 AdapterDiscoveryError；
//       load_adapter 按 entry point name 唯一解析。
//   oi_core/adapter_contract.py
//       validate_adapter 的必需方法 / 返回类型检查；它约束 adapter 对象的结构，
//       不约束 adapter 声明的能力是否存在。
//   oi_core/capabilities.py
//       DomainCapabilities 的领域钩子（账本权重、笔记摘要、世界简报、高价值 token、
//       跨压缩保留值）均可缺省；缺省等价于不贡献。
//   oi_core/tools/_core.py
//       ToolSpec.capabilities 声明工具所需能力串，TOOL_SPECS 以工具名为键。
//   oi_core/policy/_core.py
//       工具所需能力不在授予集内时判 DENY（capability_missing）；能力串是对接凭据，
//       引用必须能解析到已注册的能力。
//   oi_core/tasks/protocol.py
//       SubtaskGrant.limits 是必填的 SubtaskLimits 实例（恰一个）；
//       SubtaskLimits 承载 max_attempts / max_model_tokens / max_turns /
//       max_seconds / deadline_epoch 上界。
//   pyproject.toml
//       当前未声明任何 entry point；本仓库的注册约定由 adapter_registry 的文档串给出，
//       模型按该约定取值。
//
// 本模型只做关系完整性检查，不覆盖高效性，也不执行 adapter 的领域逻辑。

module AdapterContract

// ---------- 标识原子 ----------

// 能力名（如 "shell.exec"、"filesystem.read"、"platform.submit"）。
sig CapabilityKey {}

// entry point 注册名，即 discover_adapters 返回映射的键，也是 adapter 的运行名。
sig EntryName {}

// 工具名，对应 TOOL_SPECS 的键。
sig ToolName {}

// ---------- 已注册能力 ----------

// 已注册（可被授予）的能力定义；每个 key 只能注册一次。
sig Capability {
    key: one CapabilityKey
}

// ---------- adapter 与工具 ----------

sig Adapter {
    // adapter 声明自己需要 / 提供的能力（领域钩子与工具能力串的抽象）。
    declares: set CapabilityKey,
    // adapter 装配进运行时的工具规格。
    tools: set ToolSpec
}

sig ToolSpec {
    name: one ToolName,
    // 工具声明执行所需的能力串。
    requires: set CapabilityKey
}

// ---------- entry point ----------

// 每个 entry point 至多解析出一个 adapter；装载失败时可以为空。
sig EntryPoint {
    name: one EntryName,
    targets: set Adapter
}

// ---------- 子任务授权 ----------

sig Grant {
    limits: set Limits
}

// 子任务上界集合；抽象 max_attempts / max_model_tokens / max_turns /
// max_seconds / deadline_epoch，不做数值比较。
sig Limits {}

// ---------- 事实：注册与授权事务强制的不变式 ----------

fact entryPointAtMostOneAdapter {
    all e: EntryPoint | lone e.targets
}

fact entryPointNamesUnique {
    // 同一注册名不得出现在两个 entry point 中，否则按名解析有歧义。
    all disj e1, e2: EntryPoint | e1.name != e2.name
}

fact adapterCapabilitiesRegistered {
    all a: Adapter | a.declares in Capability.key
}

fact toolCapabilitiesRegistered {
    all t: ToolSpec | t.requires in Capability.key
}

fact grantExactlyOneLimits {
    all g: Grant | one g.limits
}

fact capabilityKeysUnique {
    all disj c1, c2: Capability | c1.key != c2.key
}

fact toolSpecNamesUnique {
    // TOOL_SPECS 是唯一注册表，工具名不得重复。
    all disj t1, t2: ToolSpec | t1.name != t2.name
}

// ---------- 断言：找“存在一组对象违反约束”的反例 ----------

assert noDanglingAdapterCapabilities {
    no a: Adapter | some (a.declares - Capability.key)
}

assert noDanglingToolCapabilities {
    no t: ToolSpec | some (t.requires - Capability.key)
}

assert allCapabilityReferencesResolve {
    (no a: Adapter | some (a.declares - Capability.key)) and
    (no t: ToolSpec | some (t.requires - Capability.key))
}

assert entryPointSingleTarget {
    all e: EntryPoint | lone e.targets
}

assert entryPointNameUnique {
    all disj e1, e2: EntryPoint | e1.name != e2.name
}

assert grantHasExactlyOneLimits {
    all g: Grant | one g.limits
}

assert capabilityKeyUnique {
    all disj c1, c2: Capability | c1.key != c2.key
}

assert toolSpecNameUnique {
    all disj t1, t2: ToolSpec | t1.name != t2.name
}

check noDanglingAdapterCapabilities for 5
check noDanglingToolCapabilities for 5
check allCapabilityReferencesResolve for 5
check entryPointSingleTarget for 5
check entryPointNameUnique for 5
check grantHasExactlyOneLimits for 5
check capabilityKeyUnique for 5
check toolSpecNameUnique for 5

// ---------- 非空性与阴性对照 ----------

// 非空性：约束集合允许至少一个完整实例，避免 check 因模型无实例而空洞地 UNSAT。
pred sampleValidConfiguration {
    some Capability
    some ad: Adapter | some ad.declares and some ad.tools
    some e: EntryPoint | some e.targets
    some g: Grant | some g.limits
}

run sampleValidConfiguration for 4

// 未经校验的第三方声明（装载前形态）：约束只覆盖已装载的 Adapter / ToolSpec，
// 不覆盖这张原始声明表。
sig RawDeclaration {
    key: one CapabilityKey
}

// 阴性对照：约束不覆盖时，求解器应能找到一个悬空 capability 引用并报 SAT。
// 同时要求至少一个已注册能力，排除“注册表为空”这种平凡反例。
// 该结果用于证明上面的 noDangling* 检查不是结构性恒真。
pred danglingCapabilityWitness {
    some Capability
    some d: RawDeclaration | d.key not in Capability.key
}

run danglingCapabilityWitness for 4
