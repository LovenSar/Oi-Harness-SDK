---- MODULE BoundaryCheckpoint ----
(*
 * BoundaryCheckpoint: 轮中检查点/打断在工具结果边界的生效状态机。
 *
 * 建模依据（仓库内真实实现，未做平台固化）：
 *   - oi_core/engine/loop.py: _run / _check_tool_result_boundary
 *       轮首检查（_inject_boundary_prompts）与工具结果边界检查共用同一套
 *       判定：截止检查点 lead 注入、收尾提示注入、预算阈值提示、信箱打断。
 *       工具批结果回填后、下一次模型请求前进入边界检查。
 *   - oi_core/engine/loop.py: _run_tool_batch
 *       结果提交后调用边界检查；打断经 checker 置位 cancel_event，
 *       由停止状态判定收口为 CANCELLED。
 *   - oi_core/orchestration/mailbox.py: route_worker_message /
 *       message_is_interrupt 把打断类消息与普通备注区分开。
 *
 * 核心命题：
 *   1. 每个检查点 lead 至多注入一次；
 *   2. 打断/取消在工具边界一定生效，不等下一轮轮首；
 *   3. 停止语义不变：completed 只走正常结束路径，cancelled 只由打断触发；
 *   4. 可达状态无死锁。
 * 本模型不覆盖高效性，不做计时与性能断言。
 *)
EXTENDS Naturals, TLC

(* 轮次上界。真实实现 max_turns = 0 表示不设上限；本模型只取 >= 1 的有界值。 *)
CONSTANT MaxTurns

(* 检查点 lead 集合（截止前多少秒提醒）。 *)
Leads == {1, 2}

Phases == {"turn_start", "model_request", "tool_batch",
           "tool_boundary", "done"}

VARIABLES
    phase,             (* 当前循环阶段 *)
    turns,             (* 已开始的模型轮数 *)
    checkpointCount,   (* Leads -> Nat：每个 lead 的注入次数 *)
    leadDue,           (* Leads -> Bool：是否已进入截止提醒窗口 *)
    finalizeRequested, (* 收尾提示是否已注入 *)
    budgetPrompted,    (* 预算阈值提示是否已注入 *)
    interruptPending,  (* 是否有待处理的打断请求 *)
    status             (* running / completed / cancelled *)

vars == <<phase, turns, checkpointCount, leadDue, finalizeRequested,
          budgetPrompted, interruptPending, status>>

Init ==
    phase = "turn_start"
    /\ turns = 0
    /\ checkpointCount = [l \in Leads |-> 0]
    /\ leadDue = [l \in Leads |-> FALSE]
    /\ finalizeRequested = FALSE
    /\ budgetPrompted = FALSE
    /\ interruptPending = FALSE
    /\ status = "running"

(*
 * 截止窗口到达：某个 lead 进入提醒区间。真实实现由 deadline 与时钟差值
 * 判定，本模型抽象为外部事件；到点后由边界动作逐条注入，不丢弃。
 *)
ArriveDeadline ==
    /\ phase \in {"turn_start", "tool_boundary"}
    /\ \E l \in Leads :
           /\ ~leadDue[l]
           /\ leadDue' = [leadDue EXCEPT ![l] = TRUE]
           /\ UNCHANGED <<turns, checkpointCount, finalizeRequested,
                          budgetPrompted, interruptPending, status, phase>>

(* 模型发出工具调用：进入工具批执行阶段。 *)
ModelRequest ==
    /\ phase = "model_request"
    /\ phase' = "tool_batch"
    /\ UNCHANGED <<turns, checkpointCount, leadDue, finalizeRequested,
                   budgetPrompted, interruptPending, status>>

(* 工具批执行：结果尚未回填，停在 tool_batch 边界前。 *)
RunToolBatch ==
    /\ phase = "tool_batch"
    /\ phase' = "tool_boundary"
    /\ UNCHANGED <<turns, checkpointCount, leadDue, finalizeRequested,
                   budgetPrompted, interruptPending, status>>

(*
 * 打断请求到达：在模型请求或工具批期间进入待处理。
 * 真实实现由信箱轮询/消息分类得到；本模型只标记待处理。
 *)
ArriveInterrupt ==
    /\ phase \in {"model_request", "tool_batch"}
    /\ ~interruptPending
    /\ interruptPending' = TRUE
    /\ UNCHANGED <<phase, turns, checkpointCount, leadDue,
                   finalizeRequested, budgetPrompted, status>>

(*
 * 边界检查：轮首与工具结果边界共用。
 *   - 到点且未注入过的检查点 lead 各注入一次；
 *   - 边界上检测到待处理打断即取消运行（不等下一轮轮首）。
 *)
BoundaryCheck ==
    /\ phase \in {"turn_start", "tool_boundary"}
    /\ checkpointCount' =
        [l \in Leads |->
            IF leadDue[l] /\ checkpointCount[l] = 0 THEN 1
            ELSE checkpointCount[l]]
    /\ status' =
        IF interruptPending THEN "cancelled"
        ELSE status
    /\ phase' =
        IF interruptPending THEN "done"
        ELSE IF turns = MaxTurns THEN "done"
        ELSE "turn_start"
    /\ turns' = IF interruptPending THEN turns ELSE turns + 1
    /\ UNCHANGED <<leadDue, budgetPrompted, finalizeRequested, interruptPending>>

(* 收尾提示：窗口到达后注入一次，本 run 内至多一次。 *)
PromptFinalize ==
    /\ phase \in {"turn_start", "tool_boundary"}
    /\ ~finalizeRequested
    /\ finalizeRequested' = TRUE
    /\ UNCHANGED <<phase, turns, checkpointCount, leadDue,
                   budgetPrompted, interruptPending, status>>

(*
 * 预算/上下文/轮数临近上限：一次性收束提示。独立于边界取消路径，
 * 只提示不拒入；本 run 内至多注入一次。
 *)
PromptBudget ==
    /\ phase \in {"turn_start", "tool_boundary"}
    /\ ~budgetPrompted
    /\ budgetPrompted' = TRUE
    /\ UNCHANGED <<phase, turns, checkpointCount, leadDue,
                   finalizeRequested, interruptPending, status>>

(* 模型直接给出文本结束：正常完成路径，仅在无待处理打断时可达。 *)
FinishText ==
    /\ phase = "model_request"
    /\ ~interruptPending
    /\ status' = "completed"
    /\ phase' = "done"
    /\ UNCHANGED <<turns, checkpointCount, leadDue, finalizeRequested,
                   budgetPrompted>>

(* 终态吸收：进入 done 后自环，不再有可推进动作；建模运行已收口。 *)
Absorb ==
    /\ phase = "done"
    /\ UNCHANGED vars

Next ==
    \/ ArriveDeadline
    \/ ModelRequest
    \/ RunToolBatch
    \/ ArriveInterrupt
    \/ BoundaryCheck
    \/ PromptFinalize
    \/ PromptBudget
    \/ FinishText
    \/ Absorb

Spec == Init /\ [][Next]_vars

(* 不变量 1：每个检查点 lead 至多注入一次。 *)
InvCheckpointAtMostOnce ==
    \A l \in Leads : checkpointCount[l] <= 1

(* 不变量 2：状态只能落在允许集合内。 *)
InvStatusAllowed ==
    status \in {"running", "completed", "cancelled"}

(* 不变量 3：cancelled 只能由待处理打断触发，停止语义不变。 *)
InvCancelledOnlyAfterInterrupt ==
    (status = "cancelled") => interruptPending

(* 不变量 4：completed 不能出现在待处理打断之后。 *)
InvCompletedOnlyWithoutInterrupt ==
    (status = "completed") => ~interruptPending

(* 活性：一旦有待处理打断，最终一定在边界收口为 cancelled。 *)
LivenessInterruptTakesEffect ==
    [] (interruptPending => <> (status = "cancelled"))
====
