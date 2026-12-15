---- MODULE RunRecovery ----
(*
 * RunRecovery: run 生命周期 x 崩溃点 x 恢复流程。
 *
 * 建模依据（仓库内真实实现，未做平台固化）：
 *   - oi_core/storage/recovery.py: recover_interrupted
 *       running 调用 -> unknown；prepared 调用 -> not_started；
 *       executed 调用（结果批未提交）-> unknown_result_committed；
 *       恢复后按是否存在未决调用落到 needs_reconciliation /
 *       waiting_approval / interrupted。
 *   - oi_core/contracts.py: RunStatus；tool_invocations.state。
 *
 * 核心命题：任意中断点都能恢复到合法状态。
 * 本模型不覆盖高效性，不做计时与性能断言。
 *)
EXTENDS Naturals, TLC

CONSTANT CallIds, BUDGET_LIMIT, MSG_LIMIT

(* 运行状态（任务给定集合；interrupted 为崩溃后待恢复的落点之一） *)
RunStates == {"running", "completed", "waiting_approval",
              "needs_reconciliation", "interrupted"}

(* 调用状态。not_started 是 recover 对 prepared 调用的落点；
   result_committed 是对账确认副作用已落账后的收口终态。 *)
CallStates == {"prepared", "running", "executed", "unknown",
               "unknown_result_committed", "not_started", "result_committed"}

(* 存在副作用不确定性、必须人工对账的调用状态 *)
UncertainStates == {"unknown", "unknown_result_committed", "running", "executed"}

(* 已落账、可以离开未决集合的调用状态 *)
FinishedStates == {"result_committed", "not_started"}

VARIABLES
    runStatus,              (* 运行状态 *)
    calls,                  (* CallIds -> CallStates *)
    crashed,                (* 进程是否已死亡、等待 recover *)
    pendingApproval,        (* 是否存在待审批请求（对应 approval_requests） *)
    checkpointExists,       (* checkpoint 是否存在 *)
    messagePosition,        (* checkpoint 记录的已落盘条数口径位置 *)
    persistedMessages,      (* 热表已落盘条数 *)
    budgetUsed,             (* 已用预算计数 *)
    recoveredUnknown        (* recover 时被判为 unknown、尚未对账的调用集合 *)

vars == <<runStatus, calls, crashed, pendingApproval, checkpointExists,
          messagePosition, persistedMessages, budgetUsed, recoveredUnknown>>

Init ==
    (* 初始为一个尚未开始的会话：runStatus 落在允许集合的 interrupted 上。 *)
    runStatus = "interrupted"
    /\ calls = [c \in CallIds |-> "not_started"]
    /\ crashed = FALSE
    /\ pendingApproval = FALSE
    /\ checkpointExists = FALSE
    /\ messagePosition = 0
    /\ persistedMessages = 0
    /\ budgetUsed = 0
    /\ recoveredUnknown = {}

(* 开始一次新的运行：清空上一轮遗留的调用与预算；
   会话消息账本跨 run 累积，messagePosition/persistedMessages 保留。 *)
Begin ==
    runStatus \in {"completed", "interrupted"}
    /\ runStatus' = "running"
    /\ calls' = [c \in CallIds |-> "not_started"]
    /\ crashed' = FALSE
    /\ pendingApproval' = FALSE
    /\ budgetUsed' = 0
    /\ recoveredUnknown' = {}
    /\ UNCHANGED <<checkpointExists, messagePosition, persistedMessages>>

(* 准备一次调用：尚未派发，占用一个预算槽。 *)
Prepare(c) ==
    /\ runStatus = "running"
    /\ crashed = FALSE
    /\ calls[c] = "not_started"
    /\ budgetUsed < BUDGET_LIMIT
    /\ calls' = [calls EXCEPT ![c] = "prepared"]
    /\ budgetUsed' = budgetUsed + 1
    /\ UNCHANGED <<runStatus, crashed, pendingApproval, checkpointExists,
                    messagePosition, persistedMessages, recoveredUnknown>>

(* 调用已派发、正在执行。 *)
Start(c) ==
    /\ runStatus = "running"
    /\ crashed = FALSE
    /\ calls[c] = "prepared"
    /\ calls' = [calls EXCEPT ![c] = "running"]
    /\ UNCHANGED <<runStatus, crashed, pendingApproval, checkpointExists,
                    messagePosition, persistedMessages, budgetUsed, recoveredUnknown>>

(* 工具执行完成；结果批尚未提交，副作用是否落账仍待对账确认。 *)
Finish(c) ==
    /\ runStatus = "running"
    /\ crashed = FALSE
    /\ calls[c] = "running"
    /\ calls' = [calls EXCEPT ![c] = "executed"]
    /\ UNCHANGED <<runStatus, crashed, pendingApproval, checkpointExists,
                    messagePosition, persistedMessages, budgetUsed, recoveredUnknown>>

(* 审批门控：挂起等待显式审批。 *)
HoldForApproval ==
    /\ runStatus = "running"
    /\ crashed = FALSE
    /\ \E c \in CallIds : calls[c] = "prepared"
    /\ runStatus' = "waiting_approval"
    /\ pendingApproval' = TRUE
    /\ UNCHANGED <<calls, crashed, checkpointExists, messagePosition, persistedMessages,
                    budgetUsed, recoveredUnknown>>

GrantApproval ==
    /\ runStatus = "waiting_approval"
    /\ runStatus' = "running"
    /\ pendingApproval' = FALSE
    /\ UNCHANGED <<calls, crashed, checkpointExists, messagePosition, persistedMessages,
                    budgetUsed, recoveredUnknown>>

(* 落盘一条消息：已落盘条数 +1；messagePosition 单调不降。 *)
PersistMessage ==
    /\ runStatus = "running"
    /\ crashed = FALSE
    /\ persistedMessages < MSG_LIMIT
    /\ persistedMessages' = persistedMessages + 1
    /\ messagePosition' = messagePosition
    /\ UNCHANGED <<runStatus, calls, crashed, pendingApproval, checkpointExists,
                    budgetUsed, recoveredUnknown>>

(* 保存 checkpoint：位置口径对齐当前已落盘条数。 *)
SaveCheckpoint ==
    /\ runStatus = "running"
    /\ crashed = FALSE
    /\ checkpointExists' = TRUE
    /\ messagePosition' = persistedMessages
    /\ UNCHANGED <<runStatus, calls, crashed, pendingApproval,
                    persistedMessages, budgetUsed, recoveredUnknown>>

(* 崩溃：可在任意点发生；进程死亡，持久化日志原样保留。 *)
Crash ==
    /\ crashed = FALSE
    /\ crashed' = TRUE
    /\ UNCHANGED <<runStatus, calls, pendingApproval, checkpointExists,
                    messagePosition, persistedMessages, budgetUsed,
                    recoveredUnknown>>

(*
 * 恢复：对应 recovery.py 的事务。
 *   running -> unknown；prepared -> not_started；
 *   executed（结果批未提交）-> unknown_result_committed；其余状态原样保留。
 *   存在 unknown/unknown_result_committed -> needs_reconciliation；
 *   否则有待审批 -> waiting_approval；否则 -> interrupted。
 *)
Recover ==
    /\ crashed = TRUE
    /\ runStatus = "running"
    /\ calls' =
        [c \in CallIds |->
            IF calls[c] = "running" THEN "unknown"
            ELSE IF calls[c] = "prepared" THEN "not_started"
            ELSE IF calls[c] = "executed" THEN "unknown_result_committed"
            ELSE calls[c]]
    /\ recoveredUnknown' = {c \in CallIds : calls'[c] \in {"unknown", "unknown_result_committed"}}
    /\ runStatus' =
        IF \E c \in CallIds : calls'[c] \in UncertainStates
        THEN "needs_reconciliation"
        ELSE IF pendingApproval THEN "waiting_approval"
        ELSE "interrupted"
    /\ crashed' = FALSE
    /\ UNCHANGED <<pendingApproval, checkpointExists, messagePosition,
                    persistedMessages, budgetUsed>>

(*
 * 续跑：从恢复落点回到 running。
 * 恢复出的 unknown 调用保留在 recoveredUnknown 中，不被当成已完成重放；
 * 只有经过 Reconcile 显式对账后才能离开该集合。
 *)
Resume ==
    /\ runStatus \in {"waiting_approval", "needs_reconciliation", "interrupted"}
    /\ runStatus' = "running"
    /\ calls' = calls
    /\ crashed' = FALSE
    /\ UNCHANGED <<pendingApproval, checkpointExists, messagePosition,
                    persistedMessages, budgetUsed, recoveredUnknown>>

(* 人工对账：确认副作用已落账，unknown/unknown_result_committed -> result_committed。 *)
ReconcilePresent(c) ==
    /\ runStatus = "needs_reconciliation"
    /\ calls[c] \in {"unknown", "unknown_result_committed"}
    /\ calls' = [calls EXCEPT ![c] = "result_committed"]
    /\ recoveredUnknown' = recoveredUnknown \ {c}
    /\ UNCHANGED <<runStatus, crashed, pendingApproval, checkpointExists,
                    messagePosition, persistedMessages, budgetUsed>>

(* 人工对账：确认未产生副作用，unknown/unknown_result_committed -> not_started。 *)
ReconcileAbsent(c) ==
    /\ runStatus = "needs_reconciliation"
    /\ calls[c] \in {"unknown", "unknown_result_committed"}
    /\ calls' = [calls EXCEPT ![c] = "not_started"]
    /\ recoveredUnknown' = recoveredUnknown \ {c}
    /\ UNCHANGED <<runStatus, crashed, pendingApproval, checkpointExists,
                    messagePosition, persistedMessages, budgetUsed>>

(* 收尾：所有调用均已落账，运行宣称 completed。 *)
Complete ==
    /\ runStatus = "running"
    /\ \forall c \in CallIds : calls[c] \in FinishedStates
    /\ runStatus' = "completed"
    /\ UNCHANGED <<calls, crashed, pendingApproval, checkpointExists,
                    messagePosition, persistedMessages, budgetUsed,
                    recoveredUnknown>>

Next ==
    \/ Begin
    \/ \E c \in CallIds : Prepare(c)
    \/ \E c \in CallIds : Start(c)
    \/ \E c \in CallIds : Finish(c)
    \/ HoldForApproval
    \/ GrantApproval
    \/ PersistMessage
    \/ SaveCheckpoint
    \/ Crash
    \/ Recover
    \/ Resume
    \/ \E c \in CallIds : ReconcilePresent(c)
    \/ \E c \in CallIds : ReconcileAbsent(c)
    \/ Complete

Spec == Init /\ [][Next]_vars

(* 不变量 1：存在 unknown / 未决调用时，运行不得宣称 completed。 *)
InvNoCompletedWithUnknown ==
    ~ (runStatus = "completed")
    \/ \forall c \in CallIds : ~ (calls[c] \in UncertainStates)

(* 不变量 2：messagePosition 不得超过热表已落盘条数。 *)
InvPositionBound ==
    messagePosition <= persistedMessages

(* 不变量 3：任何可达状态下 run 状态都落在允许集合；recover 的三个落点
 *  needs_reconciliation / waiting_approval / interrupted 均在其中。 *)
InvRunStatusAllowed ==
    runStatus \in RunStates

(* 不变量 4：仍在 recoveredUnknown 中的调用不得被当成已完成重放。 *)
InvRecoveredUnknownNotReplayed ==
    \forall c \in recoveredUnknown : ~ (calls[c] \in FinishedStates)

(* 时序性质：messagePosition 单调不降。 *)
PositionMonotonic ==
    [][messagePosition' >= messagePosition]_messagePosition
====
