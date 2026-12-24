> 当前源码路径为 `harness/verification/specs/`。下文历史执行结果保持不变，路径按当前目录登记；复现时请使用当前目录。
> 2026-12-15：旧 Runtime 兼容包已退役，原冻结门禁升级为禁止旧源码与旧静态导入（规则名保持兼容）；该记录仅更新模型对应源码位置，不代表重新执行形式化验证。

> **PR 1–7 对齐核查记录（2026-12-01）**：
> - 运行时形式化模型现状：`RunRecovery.tla`、`TurnTermination.tla`、`LedgerIntegrity.als`（2026-11-26 / 11-29 实跑通过）与后续补充的 `SubtaskLifecycle.tla`（2026-11-30，`subtask-lifecycle-run.log`，30,577 states / 10,192 distinct states）、`AdapterContract.als`（2026-11-30，`alloy-adapter-contract.log`，8 项 check `UNSAT` / 2 项 witness `SAT`）继续对应 `oi_core/` 内核契约；PR 1–7 未更改上述状态机与账本不变量。
> - 架构静态门禁与 CI 形式化作业：PR 1–7 的内核隔离、零领域泄漏（`oi_core_isolation=0`、`oi_core_domain_leak=0`）、统一 `httpx`+`orjson` 传输（`raw_urlopen_ban=0`）、`agent_runtime` 冻结棘轮与 CI 引用校验由 `tools/arch_guard.py` 在 `.github/workflows/verify.yml` 的 `offline` 作业中持续门禁；`formal-specs` 作业仅在 `workflow_dispatch` 触发，使用 Java 21，校验 SHA256 后以 `tla2tools-1.7.4.jar` 运行 14 个 TLC 模型（`RunRecovery`、`SubtaskLifecycle`、`SubagentBudgetLifecycle`、`SubagentBudgetRpcLifecycle`、`AsyncSubagentBridgeLifecycle`、`SubagentProcessLifecycle`、`TurnTermination`、`BoundaryCheckpoint`、`EventStreamLifecycle`、`BackpressureFeed`、`StreamingToolExecutor`、`PlanLifecycle`、`CompactionTiers`、`RecursiveGuard`），并以 `alloy-dist-6.2.0.jar` 运行 4 个 Alloy 模型（`AdapterContract`、`LedgerIntegrity`、`SpanTree`、`LifecycleSnapshot`），要求所有 `check` 输出以 `UNSAT` 结尾。`ToolFailureTermination`、`CompactionRequestLifecycle`、`EpochLifecycle`、`ReviewerPass` 四个 TLA 模型和 `EpochFacts`、`SkillCardProvenance`、`TargetRegistry` 三个 Alloy 模型未登记到该作业，可在本地通过 `harness/verification/specs/tools/*.jar` 手工复现。

# specs 形式化模型说明

本目录登记 Oi-CTF-Harness 的运行时契约模型：18 个 `.tla` 状态模型与 7 个顶层正式 `.als` 关系模型。`tools/probe2.als` 是 Alloy 阴性对照，不计为正式模型，共 8 个 `.als` 文件。模型检查只对给定有限状态与假设负责，不证明性能，也不自动证明模型与实现完全等价。

当前模型索引：

- **TLA+ run 恢复**：`RunRecovery.tla/.cfg`，对应 `oi_core/storage/recovery.py`、run 消息落账与 checkpoint。
- **TLA+ 轮次终态**：`TurnTermination.tla/.cfg`，对应 `oi_core/engine/loop.py` 的终态归集。
- **TLA+ 子任务账本**：`SubtaskLifecycle.tla/.cfg`，对应 `oi_core/tasks/kernel.py` 的回执和终态。
- **TLA+ 父子预算**：`SubagentBudgetLifecycle.tla/.cfg`，检查父请求与并发子任务共享 attempt/token reservation、已结算/未知终态账目，以及 `needs_reconciliation` 时保留未决 quota。
- **TLA+ 子代理预算 RPC**：`SubagentBudgetRpcLifecycle.tla/.cfg`，检查单调 request ID、attempt admission、有效/过期 settlement、fence 后撤销及未知 token 保守扣账，对应 `oi_core/tasks/process_worker.py` 与 `oi_core/budget.py`。
- **TLA+ 工具失败闸门**：`ToolFailureTermination.tla/.cfg`，对应 `oi_core/engine/loop.py`、`control.py` 与 `runtime.py`。
- **TLA+ 压缩请求生命周期**：`CompactionRequestLifecycle.tla/.cfg`，对应 `oi_core/engine/context_prep.py`、`oi_core/context/llm_compact.py` 与 `oi_core/budget.py`。
- **TLA+ 异步子代理桥**：`AsyncSubagentBridgeLifecycle.tla/.cfg`，对应 `oi_core/tasks/subagent.py`（`SubagentFuture.abandon`、`SubagentDispatcher.close_children`、`ParentResources`/`SealedJournal` 的有界封口与未知写入）、`oi_core/budget.py`（有界撤销与保留 quota）、`tools/local_chat_subagent.py` 与 `tools/web_chat/subagents.py`。
- **TLA+ 子代理进程生命周期**：`SubagentProcessLifecycle.tla/.cfg`，检查 worker 启动闸门、OS containment、父侧 fencing、worker/后代回收与关闭进展，对应 `oi_core/tasks/process_worker.py`。
- **TLA+ 有界事件流背压**：`BackpressureFeed.tla/.cfg`，对应 `oi_core/engine/streaming.py` 的 `BoundedEventFeed`；常量为 `Capacity=2`、`HardLimit=3`、`CreditWindow=1`、`MaxItems=3`，检查 `TypeOK`、`CriticalNeverDropped`、`TakenNotQueued`、`OverflowImpliesClosed`、`QueueBound` 与 `ClosedSticky`、`OverflowSticky`、`NoPublishAfterClose`，`CHECK_DEADLOCK FALSE`。
- **TLA+ 边界检查点**：`BoundaryCheckpoint.tla/.cfg`，对应 `oi_core/engine/loop.py` 的 `_run`、`_check_tool_result_boundary`、`_inject_boundary_prompts`、`_run_tool_batch` 与 `oi_core/orchestration/mailbox.py` 的路由；常量 `MaxTurns=3`，检查 `InvCheckpointAtMostOnce`、`InvStatusAllowed`、`InvCancelledOnlyAfterInterrupt`、`InvCompletedOnlyWithoutInterrupt` 与 `LivenessInterruptTakesEffect`，`CHECK_DEADLOCK TRUE`。
- **TLA+ 压缩层级与熔断**：`CompactionTiers.tla/.cfg`，对应 `oi_core/context/_core.py`、`plan_mode` 与 compaction levels 的 C7/C8 触发矩阵和 auto circuit breaker；常量 `MaxFailures=3`，检查 `TypeOK`、`AutoNotOpen`、`BreakerThreshold`、`FailuresBounded`、`TierExclusive`。
- **TLA+ 事件流生命周期**：`EventStreamLifecycle.tla/.cfg`，对应 `oi_core/engine/streaming.py` 的 `RunEventStream`；常量 `MaxEmit=3`，检查 `TypeOK` 与 `PausedStable`、`NoEventsAfterTerminal`、`ConsumeOnlyRunning`、`ClosedAbsorbing`、`FinishedEventuallyCloses`，`CHECK_DEADLOCK FALSE`。
- **TLA+ plan 生命周期**：`PlanLifecycle.tla/.cfg`，对应 C13/C17 plan gate、replan 与 stagnation exit；常量 `MaxReplan=2`、`MinGap=2`、`Stagnation=2`、`Failures=2`、`MaxFailures=3`、`TurnCap=8`，检查 `TypeOK`、`NoPlanWrite`、`ApprovalGate`、`ReplanCap`、`ReplanGap`、`StagnationStops`。
- **TLA+ 递归子代理准入**：`RecursiveGuard.tla/.cfg`，对应 `oi_core/tasks/kernel.py` 的 `MAX_NESTING_DEPTH`、`MAX_CONCURRENT_CHILDREN` 与 `reserve_child` 限额拒绝；常量 `MaxDepth=2`、`MaxConcurrent=2`、`MaxRejected=4`，检查 `TypeOK`、`DepthBounded`、`ActiveBounded`、`NoNegative`、`RejectStutters`。
- **TLA+ 流式工具执行**：`StreamingToolExecutor.tla/.cfg`，对应 `oi_core/engine/streaming.py` 的四阶段执行与 tombstone；常量 `N=3`，检查 `TypeOK`、`ExclusiveOutput`、`ResultOnlyFromCompleted`、`NotReadyNotEmitted` 与 `PrefixOrder`、`EmittedFrozen`，`CHECK_DEADLOCK FALSE`。
- **TLA+ 环境 epoch 与结论失效**：`EpochLifecycle.tla/.cfg`，检查重置/实例变更后 epoch 单调、旧结论不再 active、旧签名不进 avoid 集、平台 flag 回执不被降级，对应 `harness/src/adapters/ctf/ctf_router/board.py`（`_bump_epoch`、`reset_challenge_progress`、`add_fact`）与 `handoff.py`（`build_dossier`）。
- **TLA+ 周期审查员与平台回执**：`ReviewerPass.tla/.cfg`，检查 reviewer 只能降级结论、不能创建或撤销平台 solved、epoch 不回退，对应 `board.py`（`mark_fact_reverify`、`add_fact`）与 `supervisor.py`（`_reviewer_pass`、`_apply_reviewer_advice`）。
- **Alloy 账本引用**：`LedgerIntegrity.als`，对应 `oi_core/storage/_core.py` 与 `oi_core/storage/archive.py`。
- **Alloy adapter 引用**：`AdapterContract.als`，对应 `oi_core/adapter_registry.py`、`oi_core/adapter_contract.py`、`oi_core/capabilities.py`、`oi_core/tools/_core.py`、`oi_core/policy/_core.py` 与 `oi_core/tasks/protocol.py`。
- **Alloy epoch 事实引用**：`EpochFacts.als`，对应 `harness/src/adapters/ctf/ctf_router/contracts.py` 的 `Fact`/`Intent` 字段与 `board.add_fact` 的证据校验、`handoff.build_dossier` 的 avoid 过滤。
- **Alloy 经验卡来源**：`SkillCardProvenance.als`，对应 `tools/trace2skill.py` 的 `cluster`/`gate`/`rule_validate`/`write_incoming`。
- **Alloy 靶机寻址契约**：`TargetRegistry.als`，对应 `adapters/awd/targets.py` 与 `adapters/awd/primitives.py` 的 I5a 契约。
- **Alloy 生命周期快照**：`LifecycleSnapshot.als`，对应 `harness/src/oi_core/contracts.py` 的 `LifecycleState` 15 个状态、`_LIFECYCLE_EDGES` 与 `RunStateSnapshot`；断言 `NonTerminalHasExit`、`TerminalAbsorbs`、`CancellingOnlyToCancelled`、`NextRespectsEdge`、`TerminalSnapshotStops`、`VersionStrictlyIncreases`、`NoSnapshotCycle`，均为 `for 5 but 5 Int`，run 为 `ProgressSample`（`Queued->Preparing->ModelPending->ModelStreaming` 示例）。
- **Alloy span 树完整性**：`SpanTree.als`，对应 `harness/src/oi_core/observability/spans.py` 与 `engine/runtime.py`；断言 `EveryNonRootHasParent`、`ParentSharesTrace`、`NoCycles`、`ReachableFromRoot`、`UniqueRoot`，scope 6，run 为 `NestedSample`。

## 近期内核改动不变量登记

每个 ID 唯一对应一个 `.cfg` 中的检查名；形式化表达以同名 `.tla` operator 为准，避免在登记表复制第二份公式。边界条件、实现映射、工具版本和检查结果随该行记录。`CHECK_DEADLOCK FALSE` 的模型不把死锁检查结果计作通过。

### TFR：工具失败闸门

实现位置：`oi_core/engine/loop.py`（失败键、拒绝上限与闸门终态）、`oi_core/engine/control.py`（决策表）、`oi_core/engine/runtime.py`（失败键账目）。正式检查名位于 `ToolFailureTermination.cfg:3-19`，表达式位于 `ToolFailureTermination.tla`。

| ID | 检查名 | 约束 |
|---|---|---|
| TFR-01 | `InvStatusAllowed` | run 状态始终属于允许集合。 |
| TFR-02 | `InvRequestBound` | 模型请求数不超过有限上界。 |
| TFR-03 | `InvCallIdsIncrease` | call id 按模型规则递增且不复用。 |
| TFR-04 | `InvBatchWidthBound` | 单批工具调用宽度不越界。 |
| TFR-05 | `InvCurrentToolNameKnown` | 当前工具名属于抽象域。 |
| TFR-06 | `InvCurrentArgumentKnown` | 当前参数键属于抽象域。 |
| TFR-07 | `InvFailedKeysKnown` | 已失败键均来自抽象域。 |
| TFR-08 | `InvDistinctFailureBound` | 不同拒绝参数组合数受上界约束。 |
| TFR-09 | `InvFirstKnownFailureReturnsToModel` | 首次已知失败先回到模型纠正。 |
| TFR-10 | `InvUnknownNameRotationTerminates` | 轮换未知工具名也能在有限次数内终止。 |
| TFR-11 | `InvGuardFailureWithoutUnknownIsRuntimeError` | 无未知副作用时闸门失败归为运行时错误。 |
| TFR-12 | `InvGuardFailureIsTerminal` | 闸门触发后 run 进入终态。 |
| TFR-13 | `InvGuardFailureKeepsOriginalName` | 终态保留原始工具名证据。 |
| TFR-14 | `InvLastFailureNameKnown` | 最近失败名仍位于抽象域。 |
| TFR-15 | `InvUnknownOutcomeNeedsReconciliation` | 未知副作用结果转入人工对账。 |
| TFR-L1 | `EventualTerminal` | 有限请求预算下最终到达终态。 |

检查边界：`MaxModelRequests=6`、`MaxDistinctArguments=3`，并只枚举有限工具名/参数域；当前 TLC 为 12,886 generated / 6,388 distinct / depth 11，退出码 0，无反例。普通执行失败、并发和持久化不由此模型证明。

### CMP：压缩请求与预算结算

实现位置：`oi_core/engine/context_prep.py`、`oi_core/context/llm_compact.py`、`oi_core/budget.py`。检查名位于 `CompactionRequestLifecycle.cfg:3-12`。

| ID | 检查名 | 约束 |
|---|---|---|
| CMP-01 | `InvPhaseAllowed` | 压缩阶段属于允许状态。 |
| CMP-02 | `InvAttemptBudget` | attempt 账不超上限。 |
| CMP-03 | `InvTokenBudget` | 在模型假设内 token 账不超上限。 |
| CMP-04 | `InvNonnegativeAccounting` | 已用、预留和剩余额均非负。 |
| CMP-05 | `InvSettlementAtMostOnce` | 一个请求最多结算一次。 |
| CMP-06 | `InvSettledHasNoOpenReservation` | 已结算请求不遗留 reservation。 |
| CMP-07 | `InvProviderRequestsWereAdmitted` | 每个 provider 请求先经过 attempt 准入。 |
| CMP-08 | `InvPhaseMatchesReservation` | 阶段与 reservation 状态一致。 |
| CMP-L1 | `Termination` | 有界模型中的压缩请求最终结束。 |

检查边界：attempt limits `{0,1,2}`、token limits `{0,11,12,24}`、单次预留 12；当前 TLC 为 4,707 generated / 3,453 distinct / depth 10，退出码 0，无反例。`InvTokenBudget` 假定 provider 实际用量不大于单次预留；估算不足导致实际 usage 超额的情况未证明。

### SUB-BUD：父子模型请求预算

实现位置：`oi_core/budget.py` 的父侧 nested quota，`oi_core/tasks/kernel.py` 的 child reservation 与 terminal settlement。检查名位于 `SubagentBudgetLifecycle.cfg`。

| ID | 检查名 | 约束 |
|---|---|---|
| SUB-BUD-01 | `InvAttemptBudget` | 已准入 attempt 与活动 child 的剩余 attempt reservation 之和不超过父上限。 |
| SUB-BUD-02 | `InvTokenBudget` | 父已用 token、父在飞 reservation 与 child 剩余 ceiling 之和不超过上限。 |
| SUB-BUD-03 | `InvAttemptReservationAccounting` | 每个 child 的 attempt ceiling 分解为已准入、仍预留、正常释放或未知结算。 |
| SUB-BUD-04 | `InvTokenReservationAccounting` | 每个 child 的 token ceiling 分解为已结算、仍预留、正常释放或未知结算。 |
| SUB-BUD-05 | `InvResolvedQuotaReleased` | completed/unknown 终态释放余量；未知副作用的 reconciliation 终态可以保留 quota reservation。 |
| SUB-BUD-06 | `InvReconciliationNotForfeited` | needs_reconciliation 不伪装成已知用量或已结算 forfeiture。 |
| SUB-BUD-L1 | `PropEveryStartedChildTerminates` | 弱公平下每个已启动 child 都能收敛到完成、未知结算或待对账终态。 |

检查边界：两个 child、有限 attempt/token 上限；模型假定 provider 实际 token 用量不超过已准入预留、receipt attempts 不超过父侧 admission 计数。超额会使已用量越过配置上限，运行时阻止后续 parent/sibling 请求；对应两类 overrun 由 `harness/verification/tests/test_subagent_dispatch.py` 定向覆盖。

worker 崩溃后，剩余 child ceiling 全额计为未知用量并释放 reservation；parent-owned journal/预算回调超时或失败时进入 `needs_reconciliation`，quota reservation 保留，不进入自动重试。模型不细化持久化回调的失败时序；锁超时、部分 settle 和未知副作用路径由定向测试覆盖。模型也不证明进程创建、IPC 或 OS reaping，`SubagentProcessLifecycle` 检查受管 worker 树的抽象性质。

### B-RPC：子代理模型请求预算 RPC

实现位置：`oi_core/tasks/process_worker.py` 的 `budget_begin`、`budget_attempt`、`budget_settle`；父侧额度仍由 `RequestAttemptBudget` 管理。检查名位于 `SubagentBudgetRpcLifecycle.cfg`。

| ID | 检查名 | 命题 |
|---|---|---|
| B-RPC-01 | `InvActiveRequestWasIssued` | 当前活动请求 ID 已由本 worker 单调分配。 |
| B-RPC-02 | `InvActiveRequestNotSettled` | 活动请求不可能已经结算。 |
| B-RPC-03 | `InvRequestIdsAccountedFor` | 已分配请求均处于活动或终态集合之一。 |
| B-RPC-04 | `InvAttemptsWithinParentBudget` | 父侧累计准入 attempt 不超过上限。 |
| B-RPC-05 | `InvTokensWithinParentBudget` | 已结算 token 不超过父侧上限。 |
| B-RPC-06 | `InvTokenChargeAccounting` | 已用 token 等于已知结算与未知保守扣账之和。 |
| B-RPC-07 | `InvFencedAdmissionsStop` | fence 后不再增加父侧 attempt 准入数。 |
| B-RPC-L1 | `PropOpenRequestEventuallyResolves` | 弱公平下活动预算请求最终结算或被 fence 保守关闭。 |

检查边界：单 worker、两个单调 request ID、最多两个 attempt、单请求预留不超过 `TokenReservation`；过期或缺失 ID 的 settlement 只增加拒绝计数，不改变 token 账。未知请求按整个 reservation 扣账。模型不证明 `RequestAttemptBudget` 的实现与该抽象等价；定向测试验证实际 stale settlement、fence 撤销与 attempt 记账。

### ASY：异步子代理桥

实现位置：`oi_core/tasks/subagent.py`、local/web bridge。检查名位于 `AsyncSubagentBridgeLifecycle.cfg`。

| ID | 检查名 | 约束 |
|---|---|---|
| ASY-01 | `InvParentState` | 父运行状态属于允许集合。 |
| ASY-02 | `InvChildState` | 子任务状态属于允许集合（含 `abandoned`）。 |
| ASY-03 | `InvHandlesAreStarted` | 每个句柄均对应已启动 child。 |
| ASY-04 | `InvPollRequiresHandle` | poll 只作用于当前 run 的有效句柄。 |
| ASY-05 | `InvObservedReceiptIsCurrent` | 已观察回执与 child 当前终态一致。 |
| ASY-06 | `InvClosedHasNoRunningChildren` | 父 run 关闭后没有运行中 child（被抛弃的 child 记为 `abandoned`，不再是 run 的活 child）。 |
| ASY-07 | `InvClosedHasNoHandles` | 父 run 关闭后句柄清空。 |
| ASY-08 | `InvAbandonImpliesForced` | 抛弃之前必须先尝试过强制中断，父不能跳过升级阶梯。 |
| ASY-09 | `InvJournalState` | journal seal、在途写入和未知副作用集合保持在有限状态域。 |
| ASY-10 | `InvTerminalResourcesSealed` | child 到达任何终态时，journal 已封口。 |
| ASY-11 | `InvClosedResourcesSealed` | 父 run 关闭后所有 child journal 都已封口。 |
| ASY-12 | `InvPendingSealedWriteIsUnknown` | 封口时仍在 store 内的写入必须标记 outcome unknown。 |
| ASY-13 | `InvUnknownSideEffectKeepsQuotaReserved` | 未知副作用未核对前，父侧 quota reservation 保持占用。 |
| ASY-14 | `InvKnownTerminalQuotaReleased` | completed/failed/cancelled 终态释放 quota reservation。 |
| ASY-L1 | `Termination` | closing 最终 closed；公平性落在父的升级动作上，不假设 child 协作。 |

检查边界：单父 run、两个 child；TLC 2.19 检查 10,003 generated / 2,389 distinct / depth 14，退出码 0，无反例。模型允许父在 in-flight journal write 超过封口宽限后关闭，但要求将其标记为 unknown 并保留 quota；不建模 SQLite 内部事务。

`childState` 是**父可观察**状态：`abandoned` 表示父已停止等待并封住新预算准入和新 journal 写入。若写入已进入底层 store 且未在有界等待内结束，状态转为 `needs_reconciliation`，未用预算额度继续保留，不宣称清洁回收。Web/Local 进程桥还会终止受管 worker 进程树；本模型不保证任意注入的 `ChildRuntime` 使用进程隔离。

升级阶梯：请求取消 → 协作宽限（2s）→ 强制中断在飞 provider 读 → 强制宽限（1s）→ 抛弃并隔离 → `finish_run` 返回。公平性从 `WF_vars(ResolveChild)` 移到父的 `Escalate`/`Abandon`，因此 ASY-L1 不再依赖 child 协作——这正是 `ASYNC-CLOSE-001` 暴露的缺口。

仍未建模：provider 超时细节、SQLite 事务内部、普通工具副作用与 UI 投递。token reservation 与 RPC settlement 由 `SubagentBudgetLifecycle`、`SubagentBudgetRpcLifecycle` 分别建模；worker/后代进程回收由 `SubagentProcessLifecycle` 建模。操作系统 API、结算回调和模型实现的等价性仍需平台测试与代码复核。

### PROC：子代理 OS 进程生命周期

实现位置：`oi_core/tasks/process_worker.py`。检查名位于 `SubagentProcessLifecycle.cfg`。

| ID | 检查名 | 命题 |
|---|---|---|
| PROC-01 | `InvGateRequiresContainment` | worker 启动闸门只能在 OS containment 建立后释放。 |
| PROC-02 | `InvFactoryRequiresContainment` | spawn factory 只能在 containment 与启动闸门均就绪后执行。 |
| PROC-03 | `InvAttachFailureNeverStartsFactory` | containment attach 失败时 factory 不执行。 |
| PROC-04 | `InvReapedHasNoProcesses` | worker 标记为 reaped 时，worker 与后代均已退出。 |
| PROC-05 | `InvClosedHasNoProcesses` | 父任务关闭时，worker 与受管后代均已退出。 |
| PROC-06 | `InvFenceBlocksNewAttempts` | generation fence 生效后不再准入新的 provider attempt。 |
| PROC-07 | `InvFenceRejectsLateFrames` | fence 后收到的 worker frame 不得推进父侧已接受 frame 序号。 |
| PROC-08 | `InvFrameAccounting` | 接收的 frame 恰好被接受或拒绝一次。 |
| PROC-09 | `InvUnknownToolOutcome` | fence 时仍在执行的工具 RPC 标记为副作用未知。 |
| PROC-10 | `InvTerminatedHasNoProcesses` | watchdog 终止后 worker 与受管后代均已退出。 |
| PROC-11 | `InvResultWaitsForParentReap` | worker 报告结果后保持存活，直到父侧回收进程树。 |
| PROC-L1 | `PropClosingEventuallyResolves` | 弱公平的终止/回收动作下，closing 最终到达 closed 或父进程崩溃终态。 |
| PROC-L2 | `PropParentCrashEventuallyKillsTree` | 父进程崩溃后，watchdog 最终终止 worker 与后代。 |
| PROC-L3 | `PropResultEventuallyReaped` | worker 报告结果后，父侧最终回收进程树或 watchdog 在父崩溃后终止进程树。 |

检查边界：单个 worker、至多一个后代、有界 attempts 与 IPC frame；模型要求 worker 在交付结果后继续存活，由父侧回收整树，若父进程先崩溃则由 watchdog 终止整树。将 Windows Job Object/POSIX process group 抽象为 containment、整树终止与 parent-crash watchdog，不证明操作系统 API 本身正确。工具 RPC 仅抽象父侧“在执行”状态及未知副作用，未证明 handler 的终止时间、权限策略完整性或外部副作用可撤销；这些由实现审查与定向测试补充。当前 TLC 配置为 `MaxAttempts=2`、`MaxFrames=2`；实测结果随任务验收档案记录。

### EPO：环境 epoch 与结论失效（D1）

实现位置：`harness/src/adapters/ctf/ctf_router/board.py` 的 `_bump_epoch`、`reset_challenge_progress`、`upsert_challenges`、`add_fact`，`handoff.py` 的 `build_dossier`，`context.py` 的 `_fact_priority`/`_label_fact`。检查名位于 `EpochLifecycle.cfg:6-13`，表达式位于 `EpochLifecycle.tla`。

| ID | 检查名 | 约束 |
|---|---|---|
| EPO-01 | `InvFactStatusDomain` | 每个 fact 的 status 落在 `{active, stale, reverify}` 或未写入。 |
| EPO-02 | `InvNoActiveConclusionBelowEpoch` | 不存在 `status=active` 且 `epoch<current` 的结论类 fact（I2 核心）。 |
| EPO-03 | `InvFlagReceiptAlwaysActive` | `flag_correct` 是平台权威回执，任何可达状态下都不被降级。 |
| EPO-04 | `InvNoStaleSignatureForbidden` | 旧 epoch 的 intent 签名不出现在当前 avoid 集（硬堵通道，I2）。 |
| EPO-05 | `InvNoStaleTechniqueForbidden` | 旧 epoch 的非活跃 intent 技术同样不进 avoid 集。 |
| EPO-06 | `InvForbiddenIsCurrent` | avoid 集里的每个签名都能被当前 epoch 的尝试解释（不凭空多出）。 |

检查边界：`FactIds={"f1","f2"}`、`IntentIds={"i1","i2"}`、`ConclusionKinds={"ruled_out","confirmed"}`、`MaxEpoch=2`，`CHECK_DEADLOCK FALSE` 不计入通过。实测 TLC 2.19（`tools/tlc-epoch-lifecycle.log`）为 132,369 generated / 36,848 distinct / depth 10，退出码 0，6 条不变量无反例。模型把"结论类"抽象为 `kind ∉ {flag_correct}` 两个取值，不覆盖 `stale` 与 `reverify` 的文案呈现差异，也不覆盖并发写入与 SQLite 事务边界。

阴性对照：仓库外临时副本把 avoid 集的 epoch 过滤去掉，TLC 在第 4 个状态报 `InvNoStaleSignatureForbidden` 违反（`epoch=1`、`forbidden={"sig-1"}`、`i1.at=0`），退出码 12。对照只在临时副本进行，仓库内模型未改。

关系完整性由 `EpochFacts.als` 覆盖（`tools/alloy-epoch-facts.log`，solver sat4j，scope 5）：`ConclusionHasResolvableEvidence`、`NoStaleActiveConclusion`、`AvoidHoldsNoOldEpochRoute` 三条 check 全部 `UNSAT`；`SomeConclusionExists` 为 `SAT`（1/1），确认模型非空、不是靠空集放水。两条阴性对照分别去掉"结论必须带证据"与"avoid 由当前 epoch 派生"规则，对应 check 各变 `SAT`（1/1），其余断言不受影响。

未接入 CI：`.github/workflows/verify.yml` 的 `formal-specs` 作业当前登记 14 个 TLC 模型与 4 个 Alloy 模型；`EpochLifecycle`、`ReviewerPass` 与 `EpochFacts` 不在该作业中，只在本地通过 `harness/verification/specs/tools/*` 手工复现。接入需同步 SHA256 校验清单与作业模型列表。

### REV：周期审查员与平台回执（D2）

实现位置：`harness/src/adapters/ctf/ctf_router/reviewer.py`（动作表与角色 prompt）、`supervisor.py` 的 `_reviewer_pass`/`_reviewer_brief`/`_apply_reviewer_advice`、`board.py` 的 `mark_fact_reverify`。检查名位于 `ReviewerPass.cfg:6-12`，表达式位于 `ReviewerPass.tla`。

| ID | 检查名 | 约束 |
|---|---|---|
| REV-01 | `InvFlagsStayActive` | 平台 flag 回执在 reviewer 动作与 epoch 变更下都保持 active。 |
| REV-02 | `InvReverifyIsConclusion` | 只有结论类 fact 能进入 `reverify`；回执永远进不去。 |
| REV-03 | `InvSolvedStaysSolved` | 平台一旦判 solved，模型内没有任何动作能撤销它。 |
| REV-04 | `InvSolvedComesFromPlatform` | 不存在没有平台事件支撑的 solved。 |
| REV-05 | `PropEpochNeverDecreases` | epoch 在包含 stuttering 步的任意步上都不回退。 |

检查边界：`FactIds={"f1","f2"}`、`ChallengeIds={"c1","c2"}`、`ConclusionKinds={"ruled_out","confirmed"}`、`MaxEpoch=2`；实测 TLC 2.19（`tools/tlc-reviewer-pass.log`）为 37 generated / 18 distinct / depth 5，退出码 0，四条不变量与一条时序性质无反例。模型只表达"动作能改什么"，不覆盖响应解析、超时与 token 预算——这些由 `harness/verification/tests/test_ctf_router_reviewer.py` 的 13 条定向测试覆盖。

阴性对照（均在仓库外临时副本）：
1. 给 reviewer 增加一个撤销 solved 的动作 `ReviewerUnsolve`，TLC 在第 3 个状态报 `InvSolvedStaysSolved` 违反（`c1` 由 `ever_solved` 成员被改回 FALSE），退出码 12。
2. 把 `ReviewerReverify` 的 kind 前提放宽到任意非空 fact，TLC 在第 3 个状态报回执被置 `reverify`，退出码 12。

这两条对照说明"reviewer 不夺平台权威"不是靠 prompt 自律，而是动作集合本身没有那条边。

### SKC：经验卡来源与适用条件（D3）

实现位置：`tools/trace2skill.py` 的 `cluster`（同靶场去重）、`gate`（≥3 不同靶场）、`rule_validate`（来源/条件/脱敏）与 `write_incoming`（写盘前二次门禁）。模型位于 `SkillCardProvenance.als`。

| ID | 检查名 | 约束 |
|---|---|---|
| I4a | `NoUndersourcedCard` | 每张卡引用的观察覆盖 ≥3 个不同靶场（集合语义自动去重）。 |
| I4b | `NoCardWithoutApplicability` | 每张卡必须写适用条件。 |
| I4c | `NoDanglingSource` | 卡的每个来源必须指向存在的观察。 |

检查边界：Alloy 6.2.0（sat4j，scope 5）。实测（`tools/alloy-skill-card-provenance.log`）：三条 check 全部 `UNSAT`，`CompliantSample` 为 `SAT`（1/1），确认模型非空。两条仓库外阴性对照分别去掉 `GatedCards` 与 `CardDeclaresApplicability` 规则，对应 check 各变 `SAT`（1/1）。模型不覆盖文本解析与错误归类——那部分由 `harness/verification/tests/test_trace2skill.py` 的 Hypothesis 属性测试覆盖（签名归一化、门槛单调、聚类不刷量、脱敏拒绝）。

A3（消融显示目标题型成功率不降）需要靶场基准，未执行，不在本模型承诺内。

### TRG：靶机寻址契约（D4 I5a）

实现位置：`adapters/awd/targets.py` 的 `normalize_target_id`、`Target` 形状校验、`TargetRegistry` 唯一 id，`adapters/awd/primitives.py` 的 `http_request`/`remote_exec`/`submit_flag` 签名。模型位于 `TargetRegistry.als`。

| ID | 检查名 | 约束 |
|---|---|---|
| I5a-1 | `NoCallCarriesHost` | 调用不携带裸 host，host 只能由注册表解析。 |
| I5a-2 | `NoCallCarriesShellString` | 调用不携带 shell 拼接串，argv 必须是列表。 |
| I5a-3 | `NoUnresolvedCall` | 每个调用都解析到已注册靶机，未命中即拒绝。 |
| I5a-4 | `TargetIdsResolveUniquely` | 同一 id 只解析到一台靶机，重复注册失败。 |

检查边界：Alloy 6.2.0（sat4j，scope 5）。实测（`tools/alloy-target-registry.log`）：四条 check 全部 `UNSAT`，`CompliantSample` 为 `SAT`（1/1）。四条仓库外阴性对照逐条去掉对应规则，相应 check 各变 `SAT`（1/1），其余不受影响。

随机输入与恶意 host 串的拒绝率由 `harness/verification/tests/test_awd_primitives.py` 的 Hypothesis 覆盖（任意字符串、host 形状串、任意 path、argv 元素）。I5b（通用 shell 出网）明确不由代码层承诺，靠部署层 docker network / iptables 兜底，不在本模型与 A 项内。A2（首轮四阶段）与 A3（换平台文档）需要真实赛事靶机，未执行。


## 统一失败工件格式

每个失败至少记录以下三项，并补齐复现所需上下文：

```yaml
failure_id: <stable-id>
seed: <random seed | Hypothesis reproduction blob | deterministic model/config id>
trace: <minimized input and ordered state/action trace>
invariant_name: <exact cfg/operator/assertion name>
code_commit: <git commit>
model_or_test: <spec/test path>
command: <exact reproduction command>
tool_environment: <tool and runtime versions>
expected: <required outcome>
actual: <observed outcome>
```

Hypothesis 的缩减输入/reproduction blob 填入 `seed` 与 `trace`；TLC 使用确定性配置标识作为 `seed`、反例状态轨迹作为 `trace`；Alloy 使用 scope/bitwidth/solver 标识和 witness instance。没有随机数的检查应明确写 deterministic，不伪造随机种子。模型通过时记录命令、范围和未证明假设，不生成虚构失败工件。


## 一、环境与工具获取

### 本机 Java

- 默认 PATH：`java 1.8.0_503`（`C:\Program Files\Java\jre1.8.0_503`）。
- 另有 JDK 21：`C:\Users\user\jdk21\bin\java.exe`（Temurin 21.0.10）。
- PATH 里没有 `tla` / `tlc` / `alloy` 命令，仓库内也没有现成的 TLC / Alloy jar，以下载方式获取，放在 `harness/verification/specs/tools/`。

### 下载的 jar（本地工具，不入库）

两个 jar 均放在 `harness/verification/specs/tools/`，由 `.gitignore` 的 `/harness/verification/specs/tools/*.jar` 规则忽略（历史 `/specs/tools/*.jar` 规则仍在），不提交 git。下表 SHA256 为本机 `Get-FileHash -Algorithm SHA256` 实测值。

#### TLC：`tla2tools-1.7.4.jar`

- 版本：v1.7.4（实测启动标识 `TLC2 Version 2.19 of 08 August 2024 (rev: 5a47802)`）。
- 本地路径：`harness/verification/specs/tools/tla2tools-1.7.4.jar`
- 大小：2,274,532 B（约 2.17 MiB）。
- SHA256（实测）：`936A262061C914694DFD669A543BE24573C45D5AA0FF20A8B96B23D01E050E88`
- 来源（实际下载地址）：
  - Release 页：`https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4`
  - 资产直链：`https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar`
  - 资产名：`tla2tools.jar`，落地后改名为 `tla2tools-1.7.4.jar`。
- 运行：Java 8+ 即可，默认 PATH 的 `java 1.8.0_503` 实测可跑：

  ```powershell
  java -cp "tools/tla2tools-1.7.4.jar" tlc2.TLC -config RunRecovery.cfg RunRecovery.tla
  ```

- 校验说明：GitHub release 未随资产提供官方校验和，上表哈希为本地实物实测；换机器重新下载后用 `Get-FileHash` 比对同值，即可确认未损坏、未被替换。

#### Alloy：`alloy-dist-6.2.0.jar`

- 版本：6.2.0。
- 本地路径：`harness/verification/specs/tools/alloy-dist-6.2.0.jar`
- 大小：21,064,917 B（约 20.1 MiB，>10MB 二进制）。
- SHA256（实测）：`6037CBEEE0E8423C1C468447ED10F5FCF2F2743A2FFC39CB1C81F2905C0FDB9D`
- 来源（实际下载地址）：
  - Maven 坐标：`org.alloytools:org.alloytools.alloy.dist:6.2.0`
  - 直链：`https://repo1.maven.org/maven2/org/alloytools/org.alloytools.alloy.dist/6.2.0/org.alloytools.alloy.dist-6.2.0.jar`
- 运行：bundle 清单声明 `osgi.ee = JavaSE 17`，Java 1.8 加载不了；本机用 JDK 21（`C:\Users\user\jdk21\bin\java.exe`，Temurin 21.0.10）：

  ```powershell
  & "C:\Users\user\jdk21\bin\java.exe" -jar "tools/alloy-dist-6.2.0.jar" exec LedgerIntegrity.als
  ```

- 校验说明：Maven Central 该制品未取到 `.sha256` 侧车文件（请求 `.jar.sha256` 返回 404），上表哈希为本地实物实测；可按坐标重新下载后比对同值。

补充事实：

- TLC 不在 Maven Central（`org.tlaplus` 无制品），只从 GitHub releases 取得。
- 入库策略：`.gitignore` 已含 `/harness/verification/specs/tools/*.jar`（并保留历史 `/specs/tools/*.jar` 规则），jar 不进 git。

### 换机器复现步骤

1. 准备运行时：TLC 需要 Java 8+；Alloy 需要 JDK 17+（本机用 JDK 21，路径 `C:\Users\user\jdk21`）。
2. 按上节地址下载两个 jar 到 `harness/verification/specs/tools/`，文件名与大小同上表。
3. 校验 SHA256（PowerShell 7，在仓库根目录）：

   ```powershell
   Get-FileHash -Algorithm SHA256 harness/verification/specs/tools/tla2tools-1.7.4.jar
   Get-FileHash -Algorithm SHA256 harness/verification/specs/tools/alloy-dist-6.2.0.jar
   ```

   `Hash` 字段应分别等于上节两个实测值；不一致说明下载损坏或版本被替换。
4. 在 `harness/verification/specs/` 目录下跑 TLC：

   ```powershell
   java -cp "tools/tla2tools-1.7.4.jar" tlc2.TLC -config RunRecovery.cfg RunRecovery.tla
   ```

   预期：`1976 states generated, 631 distinct states found, 0 states left on queue`，`Model checking completed. No error has been found.`

   再跑轮次终态模型：

   ```powershell
   java -cp "tools/tla2tools-1.7.4.jar" tlc2.TLC -config TurnTermination.cfg TurnTermination.tla
   ```

   预期：`127 states generated, 63 distinct states found, 0 states left on queue`，`Model checking completed. No error has been found.`
5. 跑 Alloy（JDK 21）：

   ```powershell
   & "C:\Users\user\jdk21\bin\java.exe" -jar "tools/alloy-dist-6.2.0.jar" exec LedgerIntegrity.als
   ```

   预期：7 条 check 全部 `UNSAT`。
6. （可选）阴性对照，确认求解器能报反例：

   ```powershell
   & "C:\Users\user\jdk21\bin\java.exe" -jar "tools/alloy-dist-6.2.0.jar" exec tools/probe2.als
   ```

   预期：`allAboveFive ... SAT`（`1/1`）。

## 二、模型 1：TLA+ RunRecovery

### 文件

- `harness/verification/specs/RunRecovery.tla`
- `harness/verification/specs/RunRecovery.cfg`

### 验证的命题

**任意中断点都能恢复到合法状态。**

建模要素：

- run 状态 ∈ `{running, completed, waiting_approval, needs_reconciliation, interrupted}`。
- 调用状态 ∈ `{prepared, running, executed, unknown, unknown_result_committed, not_started}`（`not_started` 是 recover 对 `prepared` 调用的落点）。
- 状态变量：调用账 `calls`、崩溃标记 `crashed`、审批等待 `pendingApproval`、checkpoint 存在性 `checkpointExists`、`messagePosition`（已落盘条数口径）、`persistedMessages`（热表已落盘条数）、预算计数 `budgetUsed`、已判为 unknown 且尚未对账的调用集合 `recoveredUnknown`。
- 动作：`Begin`、`Prepare`、`Start`、`Finish`、`HoldForApproval`、`GrantApproval`、`PersistMessage`、`SaveCheckpoint`、`Crash`（任意点可发生）、`Recover`、`Resume`、`ReconcilePresent`、`ReconcileAbsent`、`Complete`。

配置里的有界常量（有限状态枚举所需）：

- `CallIds = {c1, c2}`
- `BUDGET_LIMIT = 3`
- `MSG_LIMIT = 3`

### 检查的不变量与时序性质

| 编号 | 名称 | 命题 |
|---|---|---|
| Inv 1 | `InvNoCompletedWithUnknown` | 存在 unknown / 未决调用时，运行不得宣称 `completed` |
| Inv 2 | `InvPositionBound` | `messagePosition` ≤ 热表已落盘条数 |
| Inv 3 | `InvRunStatusAllowed` | 任何可达状态下 run 状态都落在允许集合内 |
| Inv 4 | `InvRecoveredUnknownNotReplayed` | 仍在 `recoveredUnknown` 中的调用不得被当成已完成重放 |
| 时序 | `PositionMonotonic` | `messagePosition` 单调不降 |

### 运行命令（PowerShell 7，在 `harness/verification/specs/` 目录下）

```powershell
cd harness/verification/specs
java -cp "tools/tla2tools-1.7.4.jar" tlc2.TLC -config RunRecovery.cfg -nowarning RunRecovery.tla
```

TLC 用默认 PATH 的 Java 1.8 即可运行。

### 实跑结论：机器验证（TLC 实跑通过）

已用 TLC 实跑，原始日志：`harness/verification/specs/tools/tlc-run.log`。关键输出：

```
TLC2 Version 2.19 of 08 August 2024 (rev: 5a47802)
Finished computing initial states: 1 distinct state generated at 2026-11-26 14:56:58.
Model checking completed. No error has been found.
  Estimates of the probability that TLC did not check all reachable states
  because two distinct states had the same fingerprint:
  calculated (optimistic):  val = 4.6E-14
1976 states generated, 631 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 15.
The average outdegree of the complete state graph is 1 (minimum is 0, the maximum 5 and the 95th percentile is 3).
Finished in 01s at (2026-11-26 14:56:58)
```

- 状态数：生成 1976，不同状态 631，队列剩余 0。
- 搜索深度：15。
- 结果：4 条不变量 + 时序性质 `PositionMonotonic` 均未被违反，TLC 退出码 0。
- 指纹碰撞概率估计 4.6E-14。

### 结论来源与边界

- 结论为 **TLC 机器验证**，不是手工推演。
- 验证范围是上述有限抽象与有界常量之内：2 个调用槽、预算上界 3、消息上界 3。它不证明真实实现的所有代码路径，也不替代单元测试。
- 因为 TLC 实跑成功，**未创建** `RunRecovery.manual-enum.md`（该文件仅在工具跑不成时要求提供）。

### 建模中 TLC 反推修正的两点（如实记录）

1. 初版 `Begin` 把 `messagePosition` / `persistedMessages` 重置为 0，TLC 在第 4 个状态违反 `PositionMonotonic`。按真实会话口径修正：消息账本跨 run 累积，`Begin` 只重置调用与预算，位置计数保留。
2. 初版消息落盘条数无界，TLC 状态空间不收敛；补 `MSG_LIMIT` 上界后完成枚举。

## 三、模型 2：TLA+ TurnTermination

### 文件

- `harness/verification/specs/TurnTermination.tla`
- `harness/verification/specs/TurnTermination.cfg`

### 验证的命题

**COMPLETED 只能来自模型成功。** 轮次因重试（`RETRY`）、压缩重试（`COMPACT_RETRY`）、切换 fallback（`SWITCH_FALLBACK`）、截断升级（`TruncateEscalate`）或截断续作（`TruncateContinue`）而用尽时，运行不得把未完成工作报成正常完成。

建模依据 `oi_core/engine/loop.py` 的 `_run`：

- `pending_terminal` 是失败/截断类 `continue` 的终态兜底。前三条归集为 `MODEL_ERROR`，后两条归集为 `INCOMPLETE`。
- 模型成功返回时清除 `pending_terminal` 以及 `error`、`error_kind`、`retryable`。
- 循环因轮次用尽退出后，仅当 `status` 仍为 `COMPLETED` 时采用 `pending_terminal`。循环内 `break` 出口带显式终态，不采用它。

建模要素：

- 状态变量：`turn`（已开始轮数）、`lastAction`（最后一次模型侧动作，即 pending 的抽象）、`status`（循环内为 `running`，退出后为终态）、`error`。
- 动作：`Success`、`Retry`、`CompactRetry`、`SwitchFallback`、`TruncateEscalate`、`TruncateContinue`、`ExitTurnLimit`（轮次用尽时按 pending 归集）、`StopByBreak`（循环内显式终态出口）。
- 有界常量：`MaxTurns = 3`。

### 检查的不变量

| 编号 | 名称 | 命题 |
|---|---|---|
| Inv 1 | `InvCompletedOnlyAfterSuccess` | `completed` ⇒ 最后一次模型侧动作是 `success` |
| Inv 2 | `InvNoPendingAtCompleted` | `completed` ⇒ `lastAction ∈ {none, success}` |
| Inv 3 | `InvStatusAllowed` | 任何可达状态下 `status` 都在 `{running, completed, model_error, incomplete, max_turns}` 内 |

### 运行命令（PowerShell 7，在 `harness/verification/specs/` 目录下）

```powershell
cd harness/verification/specs
java -cp "tools/tla2tools-1.7.4.jar" tlc2.TLC -config TurnTermination.cfg TurnTermination.tla
```

默认 PATH 的 Java 1.8 可运行；实测使用 JDK 21（`C:\Users\user\jdk21\bin\java.exe`）。

### 实跑结论：机器验证（TLC 实跑通过）

原始日志：`harness/verification/specs/tools/tlc-turn-termination.log`。关键输出：

```
Finished computing initial states: 1 distinct state generated at 2026-11-29 19:48:40.
Model checking completed. No error has been found.
127 states generated, 63 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 5.
```

- 状态数：生成 127，不同状态 63，队列剩余 0。
- 搜索深度：5。
- 结果：3 条不变量均未被违反，TLC 退出码 0。指纹碰撞概率估计 2.2E-16。
- 终止性：`turn` 每次动作加 1 且受 `MaxTurns` 约束，终态无后继动作；TLC 队列耗尽（0 states left on queue）表明状态图有限且已完全枚举。

### 阴性对照

为确认模型不是结构性恒真，在仓库外临时副本中把 `ExitTurnLimit` 的 retry 分支改成直接写 `status' = "completed"`，模拟修复前丢弃 pending 的行为。TLC 报出反例：

```
Error: Invariant InvCompletedOnlyAfterSuccess is violated.
...
State 4: <Retry ...>
/\ error = "model_request_failed"
/\ status = "running"
/\ turn = 3
/\ lastAction = "retry"

State 5: <ExitTurnLimit ...>
/\ error = "model_request_failed"
/\ status = "completed"
/\ turn = 3
/\ lastAction = "retry"
```

TLC 退出码 12。对照结论：丢弃 pending、直接报 `completed` 时，检查器确实能发现 `InvCompletedOnlyAfterSuccess` 违反。阴性对照只在临时副本中进行，仓库内模型未被修改。

### 结论来源与边界

- 结论为 **TLC 机器验证**，不是手工推演。
- 抽象边界：
  - `needs_followup` 未建模。轮次用尽且最后一次动作是 `success` 时，模型允许 `completed` 与 `max_turns` 两种结果，分别对应真实实现的最终文本与工具批两条路径。
  - `MaxTurns = 0`（真实实现表示不设上限）不在本模型范围内；配置只取 `MaxTurns >= 1`。
  - 模型只覆盖上述 `status` 集合内的终态。`BUDGET_EXCEEDED`、`PERSISTENCE_ERROR`、`CANCELLED` 等 break 终态不在其中。

## 四、模型 3：Alloy LedgerIntegrity

### 文件

- `harness/verification/specs/LedgerIntegrity.als`

### 验证的命题

账本六张表之间的引用完整性：

- `messages` ↔ `messages_archive`：每条逻辑消息要么在热表要么在归档表，不同时存在、不丢失（归档先写后删）。
- `events` ↔ `events_archive`：同上，主键（`session_id, sequence`）不重复共享。
- `tool_invocations` ↔ `tool_invocations_archive`：主键（`run_id, call_id`）不重复共享；未完成调用只存在于热表。
- `checkpoints`：`message_position` ≤ 热表已落盘条数；只存调用 id 引用，且该 id 在调用账（热表或归档冷副本）中可解析。

### 运行命令（PowerShell 7，在 `harness/verification/specs/` 目录下）

```powershell
cd harness/verification/specs
& "C:\Users\user\jdk21\bin\java.exe" -jar "tools/alloy-dist-6.2.0.jar" exec LedgerIntegrity.als
```

必须用 JDK 21；默认 Java 1.8 加载不了该 jar。

### 实跑结论：机器验证（Alloy 实跑，7 条 check 全部 UNSAT）

原始日志：`harness/verification/specs/tools/alloy-run.log`；结构化回执：`harness/verification/specs/tools/alloy-ledger-receipt.json`（solver `sat4j`，scope 5，int bitwidth 4）。

```
00. check messageOneCopy           0       UNSAT
01. check messageNoLoss            0       UNSAT
02. check messagePkNotShared       0       UNSAT
03. check checkpointPositionWithinHot     0       UNSAT
04. check invocationPkNotShared     0       UNSAT
05. check unfinishedNotArchived     0       UNSAT
06. check checkpointReferenceResolves     0       UNSAT
```

- UNSAT 含义：在 scope 5（每个 sig 至多 5 个原子）内，求解器没有找到违反对应断言的实例。
- 这是有界范围内的机器求解结果，不是对无限规模的普遍性证明。

### 阴性对照（验证求解器确实能报反例）

为排除“求解器静默通过”的可能，另写了一条没有事实支撑、显然可被违反的断言：`tools/probe2.als`（“所有 A 的 f 都大于 5”）。运行结果：

```
00. check allAboveFive             0    1/1     SAT
```

- 求解器找到反例：`A$2`（`f` 未约束到 >5），明细见 `tools/probe2-solution.md` 与 `tools/probe2-receipt.json`，日志见 `tools/alloy-probe2.log`。
- 对照结论：工具链在存在反例时会报 SAT，真实模型的 7 条 UNSAT 不是工具失效造成的。

### 结论来源与边界

- 结论为 **Alloy 机器求解**，不是手工推演。
- 因为 Alloy 实跑成功，**未创建** `LedgerIntegrity.manual-counterexample.md`（该文件仅在工具跑不成时要求提供）。
- 模型把行主键抽象为原子标识，没有建模 SQL 外键级联、事务锁与 D3 结果应用标记这些归档前置条件；这些在 `archive.py` 代码层保证，不在本模型内。

## 五、模型未覆盖的内容（遗留项）

1. **并发与崩溃交错**：TLA+ 模型以单会话、单 run 为粒度；跨进程会话租约（`_leases.try_acquire`）、事务边界与崩溃恢复的交错未单独枚举。
2. **归档前置条件**：事件 / 调用归档要求所属 run 已有 D3 结果应用标记；Alloy 模型只表达归档表与热表的引用关系，未复现该准入谓词。
3. **非 running 状态下崩溃**：`recovery.py` 只捞 `status='running'` 的陈旧 run；模型里 `Crash` 可在任意点发生，但 `Recover` 入口要求 run 仍为 `running`，`waiting_approval` / `needs_reconciliation` 状态下进程死亡的路径未单独建模。
4. **领域与平台特质**：flag 形状、平台提交端点、回执语义等刻意不进模型；模型保持领域无关。
5. **轮次终态的内部关联**：`TurnTermination` 把 `needs_followup` 抽象为同一个 `success` 动作，因此不区分“最终文本完成”与“工具批后需再走一轮”；`MaxTurns = 0` 的无上限语义也未建模。
6. **其他形式化手段**：本目录使用 TLA+/TLC 检查并发与崩溃交错，使用 Alloy 检查关系约束；Hypothesis 属性测试位于 `harness/verification/tests/`。当前仓库没有 Dafny 模型或算法正确性证明，也没有为未登记 CI 的 TLA+ 与 Alloy 模型补写其他形式化对照。

## 六、目录与文件清单

当前目录保存 18 个顶层 TLA+ 模型（每个配一个同名 `.cfg`）、7 个顶层 Alloy 模型、`tools/probe2.als` 阴性对照、模型运行日志与 Alloy 回执目录。`states/` 是 TLC 临时状态目录，由 `.gitignore` 忽略；`tools/*.jar` 与 `backups/` 同样不入库。

### 6.1 TLA+ 模型

| 路径 | 职责 | 接入与证据 |
|---|---|---|
| `harness/verification/specs/RunRecovery.tla` | TLA+ 生命周期 / 崩溃 / 恢复模型 | CI `formal-specs` 登记；本地日志 `tools/tlc-run.log` |
| `harness/verification/specs/RunRecovery.cfg` | TLC 常量赋值、不变量与时序性质清单 | 随模型运行 |
| `harness/verification/specs/TurnTermination.tla` | TLA+ 轮次内终态归集模型 | CI 登记；本地日志 `tools/tlc-turn-termination.log` |
| `harness/verification/specs/TurnTermination.cfg` | TLC 常量赋值与不变量清单 | 随模型运行 |
| `harness/verification/specs/SubtaskLifecycle.tla` | TLA+ 子任务账目与终态模型 | CI 登记；本地日志 `subtask-lifecycle-run.log` |
| `harness/verification/specs/SubtaskLifecycle.cfg` | 子任务不变量与终止性质清单 | 随模型运行 |
| `harness/verification/specs/SubagentBudgetLifecycle.tla` | TLA+ 子代理预算生命周期模型 | CI 登记 |
| `harness/verification/specs/SubagentBudgetLifecycle.cfg` | 子代理预算不变量与终止性质清单 | 随模型运行 |
| `harness/verification/specs/SubagentBudgetRpcLifecycle.tla` | TLA+ 子代理预算 RPC 生命周期模型 | CI 登记 |
| `harness/verification/specs/SubagentBudgetRpcLifecycle.cfg` | 子代理预算 RPC 不变量与终止性质清单 | 随模型运行 |
| `harness/verification/specs/AsyncSubagentBridgeLifecycle.tla` | TLA+ 异步子代理桥生命周期与有界 journal 封口模型 | CI 登记 |
| `harness/verification/specs/AsyncSubagentBridgeLifecycle.cfg` | 异步桥资源封口、未知副作用及 quota 保留不变量 | 随模型运行 |
| `harness/verification/specs/SubagentProcessLifecycle.tla` | TLA+ 子代理进程生命周期模型 | CI 登记 |
| `harness/verification/specs/SubagentProcessLifecycle.cfg` | 子代理进程生命周期不变量与终止性质清单 | 随模型运行 |
| `harness/verification/specs/BoundaryCheckpoint.tla` | TLA+ 边界检查点模型 | CI 登记 |
| `harness/verification/specs/BoundaryCheckpoint.cfg` | 边界检查点不变量与活性性质清单 | 随模型运行 |
| `harness/verification/specs/EventStreamLifecycle.tla` | TLA+ 事件流生命周期模型 | CI 登记；本地记录见 `tools/local_run_log.txt` |
| `harness/verification/specs/EventStreamLifecycle.cfg` | 事件流不变量与时序性质清单 | 随模型运行 |
| `harness/verification/specs/BackpressureFeed.tla` | TLA+ 有界事件流背压模型 | CI 登记；本地记录见 `tools/local_run_log.txt` |
| `harness/verification/specs/BackpressureFeed.cfg` | 背压不变量与稳定性性质清单 | 随模型运行 |
| `harness/verification/specs/StreamingToolExecutor.tla` | TLA+ 流式工具执行模型 | CI 登记；本地记录见 `tools/local_run_log.txt` |
| `harness/verification/specs/StreamingToolExecutor.cfg` | 流式工具执行不变量与顺序性质清单 | 随模型运行 |
| `harness/verification/specs/PlanLifecycle.tla` | TLA+ plan 生命周期模型 | CI 登记；本地记录见 `tools/local_run_log.txt` |
| `harness/verification/specs/PlanLifecycle.cfg` | plan 生命周期不变量清单 | 随模型运行 |
| `harness/verification/specs/CompactionTiers.tla` | TLA+ 压缩层级与熔断模型 | CI 登记；本地记录见 `tools/local_run_log.txt` |
| `harness/verification/specs/CompactionTiers.cfg` | 压缩层级不变量清单 | 随模型运行 |
| `harness/verification/specs/RecursiveGuard.tla` | TLA+ 递归子代理准入模型 | CI 登记；本地记录见 `tools/local_run_log.txt` |
| `harness/verification/specs/RecursiveGuard.cfg` | 递归子代理准入不变量清单 | 随模型运行 |
| `harness/verification/specs/ToolFailureTermination.tla` | TLA+ 工具失败闸门模型 | 未登记 CI；本地 TLC 历史结果见前文 |
| `harness/verification/specs/ToolFailureTermination.cfg` | 工具失败闸门不变量清单 | 随模型运行 |
| `harness/verification/specs/CompactionRequestLifecycle.tla` | TLA+ 压缩请求 / 预算生命周期模型 | 未登记 CI；本地 TLC 历史结果见前文 |
| `harness/verification/specs/CompactionRequestLifecycle.cfg` | 压缩预算不变量清单 | 随模型运行 |
| `harness/verification/specs/EpochLifecycle.tla` | TLA+ 环境 epoch 与结论失效模型 | 未登记 CI；本地日志 `tools/tlc-epoch-lifecycle.log` |
| `harness/verification/specs/EpochLifecycle.cfg` | D1 六条不变量清单（EPO-01 – EPO-06） | 随模型运行 |
| `harness/verification/specs/ReviewerPass.tla` | TLA+ 周期审查员与平台回执模型 | 未登记 CI；本地日志 `tools/tlc-reviewer-pass.log` |
| `harness/verification/specs/ReviewerPass.cfg` | D2 四条不变量与一条时序性质（REV-01 – REV-05） | 随模型运行 |

### 6.2 Alloy 模型

| 路径 | 职责 | 接入与证据 |
|---|---|---|
| `harness/verification/specs/AdapterContract.als` | Alloy adapter / 能力 / 工具 / 授权引用模型 | CI 登记；本地日志 `alloy-adapter-contract.log` |
| `harness/verification/specs/LedgerIntegrity.als` | Alloy 表间引用完整性模型 | CI 登记；本地日志 `tools/alloy-run.log` 与回执 `tools/alloy-ledger-receipt.json` |
| `harness/verification/specs/LifecycleSnapshot.als` | Alloy 生命周期快照与状态转移模型 | CI 登记；本地记录见 `tools/local_run_log.txt` |
| `harness/verification/specs/SpanTree.als` | Alloy span 树完整性模型 | CI 登记；本地日志 `tools/alloy-span-tree.log` 与 `tools/local_run_log.txt` |
| `harness/verification/specs/EpochFacts.als` | Alloy fact / intent / epoch / evidence 引用完整性模型 | 未登记 CI；本地日志 `tools/alloy-epoch-facts.log`、回执 `tools/epoch-facts-receipt.json` 与反例 `tools/epoch-facts-solution.md` |
| `harness/verification/specs/SkillCardProvenance.als` | Alloy 经验卡来源与适用条件模型 | 未登记 CI；本地日志 `tools/alloy-skill-card-provenance.log` 与对应回执目录 |
| `harness/verification/specs/TargetRegistry.als` | Alloy 靶机寻址契约模型（I5a） | 未登记 CI；本地日志 `tools/alloy-target-registry.log` 与对应回执目录 |
| `harness/verification/specs/tools/probe2.als` | Alloy 阴性对照模型 | 本地日志 `tools/alloy-probe2.log`、回执 `tools/probe2-receipt.json` 与反例 `tools/probe2-solution.md` |

### 6.3 Alloy 回执目录

Alloy CLI 会在模型旁生成以检查项命名的回执目录。当前顶层保留以下目录，目录中的 `receipt.json` 记录结构化结果：

| 目录 | 内容 |
|---|---|
| `harness/verification/specs/EpochFacts/` | `SomeConclusionExists-solution-0.md`、`receipt.json` |
| `harness/verification/specs/SkillCardProvenance/` | `CompliantSample-solution-0.md`、`receipt.json` |
| `harness/verification/specs/SkillCardProvenance-neg1/` | `CompliantSample-solution-0.md`、`NoUndersourcedCard-solution-0.md`、`receipt.json` |
| `harness/verification/specs/SkillCardProvenance-neg2/` | `CompliantSample-solution-0.md`、`NoCardWithoutApplicability-solution-0.md`、`receipt.json` |
| `harness/verification/specs/TargetRegistry/` | `CompliantSample-solution-0.md`、`receipt.json` |
| `harness/verification/specs/TargetRegistry-neg-EveryCallResolves/` | `CompliantSample-solution-0.md`、`NoUnresolvedCall-solution-0.md`、`receipt.json` |
| `harness/verification/specs/TargetRegistry-neg-NoRawHostArgument/` | `CompliantSample-solution-0.md`、`NoCallCarriesHost-solution-0.md`、`receipt.json` |
| `harness/verification/specs/TargetRegistry-neg-NoRawShellString/` | `CompliantSample-solution-0.md`、`NoCallCarriesShellString-solution-0.md`、`receipt.json` |
| `harness/verification/specs/TargetRegistry-neg-TargetIdsUnique/` | `CompliantSample-solution-0.md`、`receipt.json` |
| `harness/verification/specs/TargetRegistry-neg-unique/` | `CompliantSample-solution-0.md`、`TargetIdsResolveUniquely-solution-0.md`、`receipt.json` |

### 6.4 日志、工具与临时目录

| 路径 | 职责 |
|---|---|
| `harness/verification/specs/tools/tlc-run.log` | `RunRecovery` 的 TLC 原始输出 |
| `harness/verification/specs/tools/tlc-turn-termination.log` | `TurnTermination` 的 TLC 原始输出 |
| `harness/verification/specs/tools/tlc-epoch-lifecycle.log` | `EpochLifecycle` 的 TLC 原始输出 |
| `harness/verification/specs/tools/tlc-reviewer-pass.log` | `ReviewerPass` 的 TLC 原始输出 |
| `harness/verification/specs/tools/alloy-run.log` | `LedgerIntegrity` 的 Alloy 原始输出 |
| `harness/verification/specs/tools/alloy-ledger-receipt.json` | `LedgerIntegrity` 结构化回执 |
| `harness/verification/specs/tools/alloy-epoch-facts.log` | `EpochFacts` 的 Alloy 原始输出 |
| `harness/verification/specs/tools/epoch-facts-receipt.json` | `EpochFacts` 结构化回执 |
| `harness/verification/specs/tools/epoch-facts-solution.md` | `EpochFacts` 非空实例（`SomeConclusionExists` SAT）明细 |
| `harness/verification/specs/tools/alloy-skill-card-provenance.log` | `SkillCardProvenance` 主模型与两条阴性对照的原始输出 |
| `harness/verification/specs/tools/alloy-target-registry.log` | `TargetRegistry` 主模型与四条阴性对照的原始输出 |
| `harness/verification/specs/tools/alloy-span-tree.log` | `SpanTree` 的 Alloy 原始输出 |
| `harness/verification/specs/tools/local_run_log.txt` | 2026-12-22 新增 TLA+ 与 Alloy 模型的本地运行摘要 |
| `harness/verification/specs/tools/alloy-probe2.log` | 阴性对照 `probe2.als` 的 Alloy 原始输出 |
| `harness/verification/specs/tools/probe2-receipt.json` | 阴性对照结构化回执（SAT） |
| `harness/verification/specs/tools/probe2-solution.md` | 阴性对照反例明细 |
| `harness/verification/specs/alloy-adapter-contract.log` | `AdapterContract` 的 Alloy 原始输出 |
| `harness/verification/specs/subtask-lifecycle-run.log` | `SubtaskLifecycle` 的 TLC 原始输出 |
| `harness/verification/specs/states/` | TLC 临时状态目录，gitignored |
| `harness/verification/specs/tools/tla2tools-1.7.4.jar` | TLC 工具包，本地按需下载，不入库 |
| `harness/verification/specs/tools/alloy-dist-6.2.0.jar` | Alloy 发行包，本地按需下载，不入库 |

备注：顶层 `EpochFacts/`、`SkillCardProvenance*/` 与 `TargetRegistry*/` 是 Alloy CLI 生成并保留的回执目录，与模型文件位于同一层。`tools/` 保存早期归拢的日志、回执与 `probe2.als`。TLC 的可再生状态缓存位于 gitignored 的 `states/`；本地 JAR 由上方下载命令放入 `tools/`，不进入 Git。
