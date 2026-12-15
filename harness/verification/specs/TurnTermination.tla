---- MODULE TurnTermination ----
(*
 * TurnTermination: 轮次内终态归集（pending_terminal）x 轮次用尽。
 *
 * 建模依据（仓库内真实实现，未做平台固化）：
 *   - oi_core/engine/loop.py: _run
 *       pending_terminal 是失败/截断类 continue 的终态兜底：
 *         COMPACT_RETRY    -> (MODEL_ERROR, 压缩无法在轮次预算内完成)
 *         SWITCH_FALLBACK  -> (MODEL_ERROR, 本次模型错误)
 *         RETRY            -> (MODEL_ERROR, 本次模型错误)
 *         TruncateEscalate -> (INCOMPLETE, output was truncated at the turn limit)
 *         TruncateContinue -> (INCOMPLETE, output was truncated at the turn limit)
 *       模型成功返回时清除 pending_terminal 与 error 字段。
 *       循环因轮次用尽退出后，仅当 status 仍为 COMPLETED 时采用 pending_terminal；
 *       break 出口带显式终态，不采用 pending_terminal。
 *
 * 核心命题：COMPLETED 只能来自模型成功，不得把重试/压缩重试/截断的
 * 未完成工作报成正常完成。
 * 本模型不覆盖高效性，不做计时与性能断言。
 *)
EXTENDS Naturals, TLC

(* 轮次上界。真实实现里 max_turns = 0 表示不设上限；本模型只取 >= 1 的有界值。 *)
CONSTANT MaxTurns

(* 轮次内最后一次模型侧动作；对应 pending_terminal 的有无与种类。 *)
LastActions == {"none", "success", "retry", "compact_retry", "fallback",
                "truncate_escalate", "truncate_continue"}

(* 归集为 MODEL_ERROR 的 pending 动作。 *)
RetryActions == {"retry", "compact_retry", "fallback"}

(* 归集为 INCOMPLETE 的 pending 动作。 *)
TruncateActions == {"truncate_escalate", "truncate_continue"}

Statuses == {"running", "completed", "model_error", "incomplete", "max_turns"}

VARIABLES
    turn,        (* 已开始的模型轮数 *)
    lastAction,  (* 轮次内最后一次模型侧动作 *)
    status,      (* 循环内为 running；退出后为终态 *)
    error        (* 终态错误字段；成功终态为空串 *)

vars == <<turn, lastAction, status, error>>

(* pending_terminal 中携带的错误文本按动作归类。 *)
PendingError ==
    CASE lastAction = "retry" -> "model_request_failed"
      [] lastAction = "compact_retry" -> "context_compaction_exhausted"
      [] lastAction = "fallback" -> "fallback_model_failed"
      [] lastAction \in TruncateActions -> "output_truncated"
      [] OTHER -> ""

Init ==
    turn = 0
    /\ lastAction = "none"
    /\ status = "running"
    /\ error = ""

(* 模型成功返回：清除 pending_terminal 与错误字段，进入下一轮。 *)
Success ==
    /\ status = "running"
    /\ turn < MaxTurns
    /\ turn' = turn + 1
    /\ lastAction' = "success"
    /\ status' = "running"
    /\ error' = ""

(* 以下 5 个动作对应 5 条 continue：设置 pending_terminal 后回到轮次检查。 *)
Retry ==
    /\ status = "running"
    /\ turn < MaxTurns
    /\ turn' = turn + 1
    /\ lastAction' = "retry"
    /\ status' = "running"
    /\ error' = "model_request_failed"

CompactRetry ==
    /\ status = "running"
    /\ turn < MaxTurns
    /\ turn' = turn + 1
    /\ lastAction' = "compact_retry"
    /\ status' = "running"
    /\ error' = "context_compaction_exhausted"

SwitchFallback ==
    /\ status = "running"
    /\ turn < MaxTurns
    /\ turn' = turn + 1
    /\ lastAction' = "fallback"
    /\ status' = "running"
    /\ error' = "fallback_model_failed"

TruncateEscalate ==
    /\ status = "running"
    /\ turn < MaxTurns
    /\ turn' = turn + 1
    /\ lastAction' = "truncate_escalate"
    /\ status' = "running"
    /\ error' = "output_truncated"

TruncateContinue ==
    /\ status = "running"
    /\ turn < MaxTurns
    /\ turn' = turn + 1
    /\ lastAction' = "truncate_continue"
    /\ status' = "running"
    /\ error' = "output_truncated"

(*
 * 循环因轮次用尽退出：循环内没有收口点，按 pending_terminal 归集。
 *   retry/compact_retry/fallback -> model_error
 *   truncate_escalate/truncate_continue -> incomplete
 *   success -> 最终文本报 completed；带工具调用的成功响应报 max_turns。
 *              真实实现由 needs_followup 区分，本模型不建模该标志，
 *              因此把两种结果都保留为可能。
 *   none -> 初值 COMPLETED 的理论分支；MaxTurns >= 1 时不可达。
 *)
ExitTurnLimit ==
    /\ status = "running"
    /\ turn = MaxTurns
    /\ (\/ (lastAction \in RetryActions
            /\ status' = "model_error"
            /\ error' = PendingError)
        \/ (lastAction \in TruncateActions
            /\ status' = "incomplete"
            /\ error' = PendingError)
        \/ (lastAction = "success"
            /\ (\/ status' = "completed" /\ error' = ""
                \/ status' = "max_turns" /\ error' = "turn_limit"))
        \/ (lastAction = "none"
            /\ status' = "completed"
            /\ error' = ""))
    /\ UNCHANGED <<turn, lastAction>>

(*
 * 循环内 break 出口：显式终态，不采用 pending_terminal。
 * completed 只在模型成功后的正常结束路径出现；失败 break 保持失败终态。
 *)
StopByBreak(outcome) ==
    /\ status = "running"
    /\ outcome \in {"completed", "model_error", "incomplete"}
    /\ (outcome = "completed" => lastAction = "success")
    /\ status' = outcome
    /\ error' =
        IF outcome = "completed" THEN ""
        ELSE IF outcome = "model_error" THEN "model_request_failed"
        ELSE "output_truncated"
    /\ UNCHANGED <<turn, lastAction>>

Next ==
    \/ Success
    \/ Retry
    \/ CompactRetry
    \/ SwitchFallback
    \/ TruncateEscalate
    \/ TruncateContinue
    \/ ExitTurnLimit
    \/ \E outcome \in {"completed", "model_error", "incomplete"} :
           StopByBreak(outcome)

Spec == Init /\ [][Next]_vars

(* 不变量 1：completed 只能来自最后一次模型成功。 *)
InvCompletedOnlyAfterSuccess ==
    (status = "completed") => (lastAction = "success")

(* 不变量 2：completed 时不得残留 pending_terminal（none/success 均无 pending）。 *)
InvNoPendingAtCompleted ==
    (status = "completed") => (lastAction \in {"none", "success"})

(* 不变量 3：任何可达状态下 status 都落在允许集合内。 *)
InvStatusAllowed ==
    status \in Statuses
====
