---- MODULE EventStreamLifecycle ----
(*
 * EventStreamLifecycle: RunEventStream 生命周期（oi_core/engine/streaming.py）。
 *
 * 状态：created -> running <-> paused -> finished -> closed；运行中/暂停可直接
 * cancel 进入 closed。closed 是吸收态；finished 表示运行线程已产出 RunResult。
 * 检查：暂停期间生产端仍可完成；终态后不再产出事件；只有 running 才消费；
 * closed 吸收；finished 在公平调度下最终关闭。
 *)
EXTENDS Naturals, TLC

CONSTANT MaxEmit
ASSUME MaxEmit \in Nat /\ MaxEmit >= 1

VARIABLES state, emitted, closed

vars == <<state, emitted, closed>>

Init == state = "created" /\ emitted = 0 /\ closed = FALSE

Start == state = "created" /\ state' = "running" /\ UNCHANGED <<emitted, closed>>
Pause == state = "running" /\ state' = "paused" /\ UNCHANGED <<emitted, closed>>
Resume == state = "paused" /\ state' = "running" /\ UNCHANGED <<emitted, closed>>
Consume == state = "running" /\ emitted < MaxEmit
           /\ emitted' = emitted + 1 /\ UNCHANGED <<state, closed>>
Finish == state \in {"running", "paused"} /\ state' = "finished" /\ UNCHANGED <<emitted, closed>>
Cancel == state \in {"created", "running", "paused", "finished"}
          /\ state' = "closed" /\ closed' = TRUE /\ UNCHANGED emitted
CloseFinished == state = "finished" /\ state' = "closed" /\ closed' = TRUE
                 /\ UNCHANGED emitted

Next == Start \/ Pause \/ Resume \/ Consume \/ Finish \/ Cancel \/ CloseFinished

Spec == Init /\ [][Next]_<<state, emitted, closed>> /\ WF_<<state, emitted, closed>>(CloseFinished)

TypeOK == state \in {"created", "running", "paused", "finished", "closed"}
          /\ closed \in BOOLEAN
          /\ emitted \in Nat
          /\ closed = (state = "closed")

Paused == state = "paused"
Terminal == state \in {"finished", "closed"}
Closed == state = "closed"
Running == state = "running"

(* 暂停期间禁止消费，但生产端可能完成。 *)
PausedStable == [][Paused => state' \in {"running", "finished", "closed"}]_<<state, emitted, closed>>

(* 终态 finished/closed 不再产生事件。 *)
NoEventsAfterTerminal == [][Terminal => emitted' = emitted]_<<state, emitted, closed>>

(* 只有 running 状态才可消费事件。 *)
ConsumeOnlyRunning == [][~Running => emitted' = emitted]_<<state, emitted, closed>>

(* 关闭是吸收态。 *)
ClosedAbsorbing == [][Closed => state' = "closed"]_<<state, emitted, closed>>

(* 公平调度下，已完成的流最终会关闭。 *)
FinishedEventuallyCloses == (state = "finished") ~> (state = "closed")

====