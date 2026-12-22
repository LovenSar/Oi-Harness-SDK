---- MODULE StreamingToolExecutor ----
(*
 * StreamingToolExecutor: 流式工具执行四阶段 + 墓碑（oi_core/engine/streaming.py）。
 *
 * 每个调用槽位：absent -> queued -> executing -> completed -> yielded；
 * 任意未产出槽位可被废弃进入 tombstoned，产出墓碑而非真实结果。
 * 结果按请求顺序产出：只有最小未产出下标就绪时才能 Emit。
 * 检查：产出顺序为前缀；墓碑与真实结果互斥；墓碑槽位永不产出真实结果；
 *       已产出槽位不再变化；yielded 必来自 completed。
 *)
EXTENDS Naturals, TLC

CONSTANT N
ASSUME N \in Nat /\ N >= 1

Slots == 1..N
PhaseSet == {"absent", "queued", "executing", "completed", "yielded", "tombstoned"}

VARIABLES phase, emitted, result_emitted, tombstone_emitted

vars == <<phase, emitted, result_emitted, tombstone_emitted>>

Init ==
  /\ phase = [i \in Slots |-> "absent"]
  /\ emitted = [i \in Slots |-> FALSE]
  /\ result_emitted = [i \in Slots |-> FALSE]
  /\ tombstone_emitted = [i \in Slots |-> FALSE]

Accept(i) ==
  /\ phase[i] = "absent"
  /\ phase' = [phase EXCEPT ![i] = "queued"]
  /\ UNCHANGED <<emitted, result_emitted, tombstone_emitted>>

Start(i) ==
  /\ phase[i] = "queued"
  /\ phase' = [phase EXCEPT ![i] = "executing"]
  /\ UNCHANGED <<emitted, result_emitted, tombstone_emitted>>

Finish(i) ==
  /\ phase[i] = "executing"
  /\ phase' = [phase EXCEPT ![i] = "completed"]
  /\ UNCHANGED <<emitted, result_emitted, tombstone_emitted>>

Discard(i) ==
  /\ phase[i] \in {"queued", "executing", "completed"}
  /\ ~emitted[i]
  /\ phase' = [phase EXCEPT ![i] = "tombstoned"]
  /\ UNCHANGED <<emitted, result_emitted, tombstone_emitted>>

IsHead(i) == \A j \in 1..(i - 1): emitted[j]

Emit(i) ==
  /\ ~emitted[i]
  /\ IsHead(i)
  /\ phase[i] = "completed"
  /\ phase' = [phase EXCEPT ![i] = "yielded"]
  /\ emitted' = [emitted EXCEPT ![i] = TRUE]
  /\ result_emitted' = [result_emitted EXCEPT ![i] = TRUE]
  /\ UNCHANGED tombstone_emitted

EmitTombstone(i) ==
  /\ ~emitted[i]
  /\ IsHead(i)
  /\ phase[i] = "tombstoned"
  /\ phase' = phase
  /\ emitted' = [emitted EXCEPT ![i] = TRUE]
  /\ tombstone_emitted' = [tombstone_emitted EXCEPT ![i] = TRUE]
  /\ UNCHANGED result_emitted

Next == \E i \in Slots:
  Accept(i) \/ Start(i) \/ Finish(i) \/ Discard(i) \/ Emit(i) \/ EmitTombstone(i)

Spec == Init /\ [][Next]_vars

TypeOK ==
  /\ \A i \in Slots: phase[i] \in PhaseSet
  /\ \A i \in Slots: emitted[i] \in BOOLEAN
  /\ \A i \in Slots: result_emitted[i] \in BOOLEAN
  /\ \A i \in Slots: tombstone_emitted[i] \in BOOLEAN

(* 产出严格遵守请求顺序：已产出集合是 1..N 的前缀。 *)
PrefixOrder == [][\A i, j \in Slots: (i < j /\ emitted[j]) => emitted[i]]_vars

(* 真实结果与墓碑互斥，且 emitted 等价于二者之一。 *)
ExclusiveOutput ==
  \A i \in Slots:
    /\ ~(result_emitted[i] /\ tombstone_emitted[i])
    /\ (result_emitted[i] \/ tombstone_emitted[i]) = emitted[i]

(* 真实结果只能来自 completed→yielded；墓碑不产出真实结果。 *)
ResultOnlyFromCompleted ==
  \A i \in Slots:
    /\ (result_emitted[i] => phase[i] = "yielded")
    /\ (tombstone_emitted[i] => phase[i] = "tombstoned")
    /\ (phase[i] = "yielded" => result_emitted[i])

(* 已产出槽位不再改变阶段。 *)
EmittedFrozen ==
  [][\A i \in Slots: emitted[i] => phase'[i] = phase[i]]_vars

(* 未产出且 absent/queued/executing 的槽位不可能产出结果。 *)
NotReadyNotEmitted ==
  \A i \in Slots:
    phase[i] \in {"absent", "queued", "executing"} => ~emitted[i]

====