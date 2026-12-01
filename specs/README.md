> **PR 1–7 对齐核查记录（2026-12-01）**：
> - 运行时形式化模型现状：`RunRecovery.tla`、`TurnTermination.tla`、`LedgerIntegrity.als`（2026-11-26 / 11-29 实跑通过）与后续补充的 `SubtaskLifecycle.tla`（2026-11-30，`subtask-lifecycle-run.log`，30,577 states / 10,192 distinct states）、`AdapterContract.als`（2026-11-30，`alloy-adapter-contract.log`，8 项 check `UNSAT` / 2 项 witness `SAT`）继续对应 `oi_core/` 内核契约；PR 1–7 未更改上述状态机与账本不变量。
> - 架构静态门禁与 CI 形式化作业：PR 1–7 的内核隔离、零领域泄漏（`oi_core_isolation=0`、`oi_core_domain_leak=0`）、统一 `httpx`+`orjson` 传输（`raw_urlopen_ban=0`）、`agent_runtime` 冻结棘轮与 CI 引用校验由 `tools/arch_guard.py` 在 `.github/workflows/verify.yml` 的 `offline` 作业中持续门禁；`.github/workflows/verify.yml` 同时提供 `workflow_dispatch` 触发的 `formal-specs` 作业（校验 SHA256 后使用 `tla2tools-1.7.4.jar` 运行 `RunRecovery` / `SubtaskLifecycle` / `SubagentBudgetLifecycle` / `TurnTermination` 的 TLC 检验，并使用 `alloy-dist-6.2.0.jar` 运行 `AdapterContract` / `LedgerIntegrity` 的 Alloy `check` 断言并要求全部 `UNSAT`），本地仍可通过 `specs/tools/*.jar` 手工复现。

# specs 形式化模型说明

本目录登记 Oi-CTF-Harness 的运行时契约模型：七个 TLA+ 状态模型与两个 Alloy 关系模型。`tools/probe2.als` 是 Alloy 阴性对照，不计为正式模型。模型检查只对给定有限状态与假设负责，不证明性能，也不自动证明模型与实现完全等价。

当前模型索引：

- **TLA+ run 恢复**：`RunRecovery.tla/.cfg`，对应 `oi_core/storage/recovery.py`、run 消息落账与 checkpoint。
- **TLA+ 轮次终态**：`TurnTermination.tla/.cfg`，对应 `oi_core/engine/loop.py` 的终态归集。
- **TLA+ 子任务账本**：`SubtaskLifecycle.tla/.cfg`，对应 `oi_core/tasks/kernel.py` 的回执和终态。
- **TLA+ 父子预算**：`SubagentBudgetLifecycle.tla/.cfg`，检查父请求与并发子任务共享 attempt/token reservation、终态结算及未知用量保守扣账。
- **TLA+ 工具失败闸门**：`ToolFailureTermination.tla/.cfg`，对应 `oi_core/engine/loop.py`、`control.py` 与 `runtime.py`。
- **TLA+ 压缩请求生命周期**：`CompactionRequestLifecycle.tla/.cfg`，对应 `oi_core/engine/context_prep.py`、`oi_core/context/llm_compact.py` 与 `oi_core/budget.py`。
- **TLA+ 异步子代理桥**：`AsyncSubagentBridgeLifecycle.tla/.cfg`，对应 `oi_core/tasks/subagent.py`（`SubagentFuture.abandon`、`SubagentDispatcher.close_children`、`ParentResources`/`SealedJournal`）、`oi_core/budget.py`（`revoke`）、`tools/local_chat_subagent.py` 与 `tools/web_chat/subagents.py`。
- **Alloy 账本引用**：`LedgerIntegrity.als`，对应 `oi_core/storage/_core.py` 与 `oi_core/storage/archive.py`。
- **Alloy adapter 引用**：`AdapterContract.als`，对应 `oi_core/adapter_registry.py`、`oi_core/adapter_contract.py`、`oi_core/capabilities.py`、`oi_core/tools/_core.py`、`oi_core/policy/_core.py` 与 `oi_core/tasks/protocol.py`。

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
| SUB-BUD-05 | `InvTerminalQuotaReleased` | child 到达 completed/unknown 后不保留额度。 |
| SUB-BUD-L1 | `PropEveryStartedChildTerminates` | 弱公平下每个已启动 child 都能收敛到正常完成或未知结算终态。 |

检查边界：两个 child、有限 attempt/token 上限；模型假定 provider 实际 token 用量不超过已准入预留。异常退出将剩余 child ceiling 全额记为未知用量，不据此自动重试外部副作用。模型未枚举 `on_reserve` 持久化回调失败；预留/attempt veto 回滚及结算失败撤销 parent admission 由 `tests/test_subagent_dispatch.py` 定向覆盖。模型也不证明进程创建、IPC 或 OS reaping，后续由进程生命周期模型覆盖。

### ASY：异步子代理桥

实现位置：`oi_core/tasks/subagent.py`、local/web bridge。检查名位于 `AsyncSubagentBridgeLifecycle.cfg:3-12`。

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
| ASY-L1 | `Termination` | closing 最终 closed；公平性落在父的升级动作上，不假设 child 协作。 |

检查边界：单父 run、两个 child；当前 TLC 为 5,473 generated / 1,449 distinct / depth 10，退出码 0，无反例。

`childState` 是**父可观察**状态，不是线程是否仍存在：`abandoned` 表示父已停止等待并把该 child 从父预算与父日志上封掉，线程可能仍在 provider 读里打转，但它再也不能花父 run 的钱、写父 run 的日志或改父会话状态（实现见 `SealedJournal`、`RequestAttemptBudget.revoke`）。

升级阶梯：请求取消 → 协作宽限（2s）→ 强制中断在飞 provider 读 → 强制宽限（1s）→ 抛弃并隔离 → `finish_run` 返回。公平性从 `WF_vars(ResolveChild)` 移到父的 `Escalate`/`Abandon`，因此 ASY-L1 不再依赖 child 协作——这正是 `ASYNC-CLOSE-001` 暴露的缺口。

仍未建模：provider 超时细节、工具副作用、token 记账、进程崩溃、持久化与 UI 投递。父 run 关闭后遗留的线程本身不被消灭（Python 无法强杀线程），只能保证它被隔离；这一残余风险已记录在 `../docs/work/20261201-OI全组件三性验收.md`。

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
- PATH 里没有 `tla` / `tlc` / `alloy` 命令，仓库内也没有现成的 TLC / Alloy jar，以下载方式获取，放在 `specs\tools\`。

### 下载的 jar（本地工具，不入库）

两个 jar 均放在 `specs\tools\`，由 `.gitignore` 第 85 行 `/specs/tools/*.jar` 忽略，不提交 git。下表 SHA256 为本机 `Get-FileHash -Algorithm SHA256` 实测值。

#### TLC：`tla2tools-1.7.4.jar`

- 版本：v1.7.4（实测启动标识 `TLC2 Version 2.19 of 08 August 2024 (rev: 5a47802)`）。
- 本地路径：`C:\work\Oi-CTF-Harness\specs\tools\tla2tools-1.7.4.jar`
- 大小：2,274,532 B（约 2.17 MiB）。
- SHA256（实测）：`936A262061C914694DFD669A543BE24573C45D5AA0FF20A8B96B23D01E050E88`
- 来源（本次实际下载地址）：
  - Release 页：`https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4`
  - 资产直链：`https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar`
  - 资产名：`tla2tools.jar`，落地后改名为 `tla2tools-1.7.4.jar`。
- 运行：Java 8+ 即可，默认 PATH 的 `java 1.8.0_503` 实测可跑：

  ```powershell
  java -cp "tools\tla2tools-1.7.4.jar" tlc2.TLC -config RunRecovery.cfg RunRecovery.tla
  ```

- 校验说明：GitHub release 未随资产提供官方校验和，上表哈希为本地实物实测；换机器重新下载后用 `Get-FileHash` 比对同值，即可确认未损坏、未被替换。

#### Alloy：`alloy-dist-6.2.0.jar`

- 版本：6.2.0。
- 本地路径：`C:\work\Oi-CTF-Harness\specs\tools\alloy-dist-6.2.0.jar`
- 大小：21,064,917 B（约 20.1 MiB，>10MB 二进制）。
- SHA256（实测）：`6037CBEEE0E8423C1C468447ED10F5FCF2F2743A2FFC39CB1C81F2905C0FDB9D`
- 来源（本次实际下载地址）：
  - Maven 坐标：`org.alloytools:org.alloytools.alloy.dist:6.2.0`
  - 直链：`https://repo1.maven.org/maven2/org/alloytools/org.alloytools.alloy.dist/6.2.0/org.alloytools.alloy.dist-6.2.0.jar`
- 运行：bundle 清单声明 `osgi.ee = JavaSE 17`，Java 1.8 加载不了；本机用 JDK 21（`C:\Users\user\jdk21\bin\java.exe`，Temurin 21.0.10）：

  ```powershell
  & "C:\Users\user\jdk21\bin\java.exe" -jar "tools\alloy-dist-6.2.0.jar" exec LedgerIntegrity.als
  ```

- 校验说明：Maven Central 该制品未取到 `.sha256` 侧车文件（请求 `.jar.sha256` 返回 404），上表哈希为本地实物实测；可按坐标重新下载后比对同值。

补充事实：

- TLC 不在 Maven Central（`org.tlaplus` 无制品），只从 GitHub releases 取得。
- 入库策略：`.gitignore` 已含 `/specs/tools/*.jar`（第 85 行），jar 不进 git；本次未修改 `.gitignore`，也未执行 `git add` / `git commit`。

### 换机器复现步骤

1. 准备运行时：TLC 需要 Java 8+；Alloy 需要 JDK 17+（本机用 JDK 21，路径 `C:\Users\user\jdk21`）。
2. 按上节地址下载两个 jar 到 `specs\tools\`，文件名与大小同上表。
3. 校验 SHA256（PowerShell 7，在仓库根目录）：

   ```powershell
   Get-FileHash -Algorithm SHA256 specs\tools\tla2tools-1.7.4.jar
   Get-FileHash -Algorithm SHA256 specs\tools\alloy-dist-6.2.0.jar
   ```

   `Hash` 字段应分别等于上节两个实测值；不一致说明下载损坏或版本被替换。
4. 在 `specs\` 目录下跑 TLC：

   ```powershell
   java -cp "tools\tla2tools-1.7.4.jar" tlc2.TLC -config RunRecovery.cfg RunRecovery.tla
   ```

   预期：`1976 states generated, 631 distinct states found, 0 states left on queue`，`Model checking completed. No error has been found.`

   再跑轮次终态模型：

   ```powershell
   java -cp "tools\tla2tools-1.7.4.jar" tlc2.TLC -config TurnTermination.cfg TurnTermination.tla
   ```

   预期：`127 states generated, 63 distinct states found, 0 states left on queue`，`Model checking completed. No error has been found.`
5. 跑 Alloy（JDK 21）：

   ```powershell
   & "C:\Users\user\jdk21\bin\java.exe" -jar "tools\alloy-dist-6.2.0.jar" exec LedgerIntegrity.als
   ```

   预期：7 条 check 全部 `UNSAT`。
6. （可选）阴性对照，确认求解器能报反例：

   ```powershell
   & "C:\Users\user\jdk21\bin\java.exe" -jar "tools\alloy-dist-6.2.0.jar" exec tools\probe2.als
   ```

   预期：`allAboveFive ... SAT`（`1/1`）。

## 二、模型 1：TLA+ RunRecovery

### 文件

- `C:\work\Oi-CTF-Harness\specs\RunRecovery.tla`
- `C:\work\Oi-CTF-Harness\specs\RunRecovery.cfg`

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

### 运行命令（PowerShell 7，在 `specs\` 目录下）

```powershell
cd C:\work\Oi-CTF-Harness\specs
java -cp "tools\tla2tools-1.7.4.jar" tlc2.TLC -config RunRecovery.cfg -nowarning RunRecovery.tla
```

TLC 用默认 PATH 的 Java 1.8 即可运行。

### 实跑结论：机器验证（TLC 实跑通过）

已用 TLC 实跑，原始日志：`C:\work\Oi-CTF-Harness\specs\tools\tlc-run.log`。关键输出：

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

- `C:\work\Oi-CTF-Harness\specs\TurnTermination.tla`
- `C:\work\Oi-CTF-Harness\specs\TurnTermination.cfg`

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

### 运行命令（PowerShell 7，在 `specs\` 目录下）

```powershell
cd C:\work\Oi-CTF-Harness\specs
java -cp "tools\tla2tools-1.7.4.jar" tlc2.TLC -config TurnTermination.cfg TurnTermination.tla
```

默认 PATH 的 Java 1.8 可运行；本次实测使用 JDK 21（`C:\Users\user\jdk21\bin\java.exe`）。

### 实跑结论：机器验证（TLC 实跑通过）

原始日志：`C:\work\Oi-CTF-Harness\specs\tools\tlc-turn-termination.log`。关键输出：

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

- `C:\work\Oi-CTF-Harness\specs\LedgerIntegrity.als`

### 验证的命题

账本六张表之间的引用完整性：

- `messages` ↔ `messages_archive`：每条逻辑消息要么在热表要么在归档表，不同时存在、不丢失（归档先写后删）。
- `events` ↔ `events_archive`：同上，主键（`session_id, sequence`）不重复共享。
- `tool_invocations` ↔ `tool_invocations_archive`：主键（`run_id, call_id`）不重复共享；未完成调用只存在于热表。
- `checkpoints`：`message_position` ≤ 热表已落盘条数；只存调用 id 引用，且该 id 在调用账（热表或归档冷副本）中可解析。

### 运行命令（PowerShell 7，在 `specs\` 目录下）

```powershell
cd C:\work\Oi-CTF-Harness\specs
& "C:\Users\user\jdk21\bin\java.exe" -jar "tools\alloy-dist-6.2.0.jar" exec LedgerIntegrity.als
```

必须用 JDK 21；默认 Java 1.8 加载不了该 jar。

### 实跑结论：机器验证（Alloy 实跑，7 条 check 全部 UNSAT）

原始日志：`C:\work\Oi-CTF-Harness\specs\tools\alloy-run.log`；结构化回执：`C:\work\Oi-CTF-Harness\specs\tools\alloy-ledger-receipt.json`（solver `sat4j`，scope 5，int bitwidth 4）。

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

为排除“求解器静默通过”的可能，另写了一条没有事实支撑、显然可被违反的断言：`tools\probe2.als`（“所有 A 的 f 都大于 5”）。运行结果：

```
00. check allAboveFive             0    1/1     SAT
```

- 求解器找到反例：`A$2`（`f` 未约束到 >5），明细见 `tools\probe2-solution.md` 与 `tools\probe2-receipt.json`，日志见 `tools\alloy-probe2.log`。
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
6. **其他形式化手段**：本次只使用 TLC（时序错）与 Alloy（关系错）；未引入 Hypothesis / TLA+ 之外的模型检验器，也未做 Dafny 算法正确性证明。

## 六、目录与文件清单

| 路径 | 职责 | 结论来源 |
|---|---|---|
| `C:\work\Oi-CTF-Harness\specs\RunRecovery.tla` | TLA+ 生命周期 / 崩溃 / 恢复模型 | TLC 实跑通过 |
| `C:\work\Oi-CTF-Harness\specs\RunRecovery.cfg` | TLC 常量赋值、不变量与时序性质清单 | 随模型实跑 |
| `C:\work\Oi-CTF-Harness\specs\TurnTermination.tla` | TLA+ 轮次内终态归集模型 | TLC 实跑通过 |
| `C:\work\Oi-CTF-Harness\specs\TurnTermination.cfg` | TLC 常量赋值与不变量清单 | 随模型实跑 |
| `C:\work\Oi-CTF-Harness\specs\SubtaskLifecycle.tla` | TLA+ 子任务账目与终态模型 | TLC 历史结果见模型日志/验收档案 |
| `C:\work\Oi-CTF-Harness\specs\SubtaskLifecycle.cfg` | 子任务不变量与终止性质清单 | 随模型实跑 |
| `C:\work\Oi-CTF-Harness\specs\ToolFailureTermination.tla` | TLA+ 工具失败闸门模型 | 本轮 TLC：12,886 generated / 6,388 distinct，无反例 |
| `C:\work\Oi-CTF-Harness\specs\ToolFailureTermination.cfg` | 工具失败闸门不变量清单 | 本轮 TLC 退出码 0 |
| `C:\work\Oi-CTF-Harness\specs\CompactionRequestLifecycle.tla` | TLA+ 压缩请求/预算生命周期模型 | 本轮 TLC：4,707 generated / 3,453 distinct，无反例 |
| `C:\work\Oi-CTF-Harness\specs\CompactionRequestLifecycle.cfg` | 压缩预算不变量清单 | 本轮 TLC 退出码 0 |
| `C:\work\Oi-CTF-Harness\specs\AsyncSubagentBridgeLifecycle.tla` | TLA+ 异步子代理桥生命周期模型 | 本轮 TLC：5,473 generated / 1,449 distinct / depth 10，无反例（公平性移到父的升级阶梯，不假设 child 协作） |
| `C:\work\Oi-CTF-Harness\specs\AsyncSubagentBridgeLifecycle.cfg` | 异步桥不变量清单 | 本轮 TLC 退出码 0 |
| `C:\work\Oi-CTF-Harness\specs\LedgerIntegrity.als` | Alloy 表间引用完整性模型 | Alloy 历史实跑，7 check UNSAT |
| `C:\work\Oi-CTF-Harness\specs\AdapterContract.als` | Alloy adapter/能力/工具/授权引用模型 | 2026-11-30：8 check UNSAT，非空实例与阴性 witness 均 SAT |
| `C:\work\Oi-CTF-Harness\specs\README.md` | 本说明文件 | — |
| `C:\work\Oi-CTF-Harness\specs\tools\tla2tools-1.7.4.jar` | TLC 工具包（本地，不入 git） | — |
| `C:\work\Oi-CTF-Harness\specs\tools\alloy-dist-6.2.0.jar` | Alloy 发行包（本地，不入 git，>10MB） | — |
| `C:\work\Oi-CTF-Harness\specs\tools\tlc-run.log` | RunRecovery 的 TLC 实跑原始输出 | 机器验证证据 |
| `C:\work\Oi-CTF-Harness\specs\tools\tlc-turn-termination.log` | TurnTermination 的 TLC 实跑原始输出 | 机器验证证据 |
| `C:\work\Oi-CTF-Harness\specs\tools\alloy-run.log` | Alloy 实跑原始输出 | 机器验证证据 |
| `C:\work\Oi-CTF-Harness\specs\tools\alloy-ledger-receipt.json` | Alloy 结构化回执（sat4j / scope 5 / bitwidth 4） | 机器验证证据 |
| `C:\work\Oi-CTF-Harness\specs\tools\probe2.als` | Alloy 阴性对照模型 | 工具链自检 |
| `C:\work\Oi-CTF-Harness\specs\tools\probe2-receipt.json` | 阴性对照结构化回执（SAT） | 工具链自检证据 |
| `C:\work\Oi-CTF-Harness\specs\tools\probe2-solution.md` | 阴性对照反例明细 | 工具链自检证据 |
| `C:\work\Oi-CTF-Harness\specs\tools\alloy-probe2.log` | 阴性对照原始输出 | 工具链自检证据 |

备注：Alloy CLI 每次运行会在 spec 旁边生成以模块名命名的回执目录（如 `LedgerIntegrity\`、`probe2\`）；本次已把其中证据文件归拢到 `tools\`，可再生的状态缓存与空目录未保留。
