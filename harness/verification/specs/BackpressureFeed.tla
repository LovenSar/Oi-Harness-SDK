---- MODULE BackpressureFeed ----
(*
 * BackpressureFeed: BoundedEventFeed 的抽象模型（oi_core/engine/streaming.py）。
 *
 * 队列装数据帧；容量满时投放淘汰最旧非关键帧并记丢弃数（gap），队列达到
 * 硬上限时清掉全部非关键帧、置 overflow 并以 closed 终止（source_lost）。
 * 关键帧永不淘汰也永不丢弃。信用窗口限制阻塞投放的在途帧数，消费数据帧时
 * 归还一个信用。模型把溢出拆成紧随投放的独立原子动作，便于穷举。
 * 检查：关键帧不丢；关闭/溢出是吸收态；信用在 [0, CreditWindow]；队列长度
 * 不超过硬上限；已取帧与队列不相交；溢出附带关闭。
 *)
EXTENDS Naturals, Sequences, TLC

CONSTANTS Capacity, HardLimit, CreditWindow, MaxItems
ASSUME Capacity >= 1
ASSUME HardLimit >= Capacity
ASSUME CreditWindow >= 1
ASSUME CreditWindow <= Capacity
ASSUME MaxItems >= 1

VARIABLES queue, crit_ids, taken, dropped_total, overflowed, closed, credits, next_id

vars == <<queue, crit_ids, taken, dropped_total, overflowed, closed, credits, next_id>>

Init ==
  /\ queue = <<>>
  /\ crit_ids = {}
  /\ taken = {}
  /\ dropped_total = 0
  /\ overflowed = FALSE
  /\ closed = FALSE
  /\ credits = CreditWindow
  /\ next_id = 0

RemoveAt(s, idx) ==
  [i \in 1..(Len(s) - 1) |-> IF i < idx THEN s[i] ELSE s[i + 1]]

(* 淘汰最旧的非关键帧；没有可淘汰帧时原样返回，丢弃数为 0。 *)
RemoveOldestNC(s, cset) ==
  IF \E i \in 1..Len(s): s[i] \notin cset
  THEN LET idx == CHOOSE i \in 1..Len(s): s[i] \notin cset
       IN <<RemoveAt(s, idx), 1>>
  ELSE <<s, 0>>

RECURSIVE KeepCrit(_)
KeepCrit(s) ==
  IF Len(s) = 0
  THEN <<>>
  ELSE IF s[1] \in crit_ids
       THEN <<s[1]>> \o KeepCrit(Tail(s))
       ELSE KeepCrit(Tail(s))

PublishNonBlock(critical) ==
  LET id == next_id + 1
      evicted == IF Len(queue) >= Capacity
                 THEN RemoveOldestNC(queue, crit_ids)
                 ELSE <<queue, 0>>
      q1 == evicted[1]
  IN /\ ~closed
     /\ next_id < MaxItems
     /\ queue' = Append(q1, id)
     /\ crit_ids' = IF critical THEN crit_ids \cup {id} ELSE crit_ids
     /\ dropped_total' = dropped_total + evicted[2]
     /\ overflowed' = overflowed
     /\ closed' = closed
     /\ next_id' = id
     /\ UNCHANGED <<taken, credits>>

PublishBlock(critical) ==
  LET id == next_id + 1
      evicted == IF Len(queue) >= Capacity
                 THEN RemoveOldestNC(queue, crit_ids)
                 ELSE <<queue, 0>>
      q1 == evicted[1]
  IN /\ ~closed
     /\ credits > 0
     /\ next_id < MaxItems
     /\ queue' = Append(q1, id)
     /\ crit_ids' = IF critical THEN crit_ids \cup {id} ELSE crit_ids
     /\ dropped_total' = dropped_total + evicted[2]
     /\ overflowed' = overflowed
     /\ closed' = closed
     /\ next_id' = id
     /\ credits' = credits - 1
     /\ UNCHANGED taken

Overflow ==
  LET kept == KeepCrit(queue)
      removed == Len(queue) - Len(kept)
  IN /\ ~closed
     /\ Len(queue) >= HardLimit
     /\ queue' = kept
     /\ dropped_total' = dropped_total + removed
     /\ overflowed' = TRUE
     /\ closed' = TRUE
     /\ UNCHANGED <<crit_ids, taken, credits, next_id>>

Take ==
  /\ Len(queue) > 0
  /\ taken' = taken \cup {queue[1]}
  /\ queue' = Tail(queue)
  /\ credits' = IF credits < CreditWindow THEN credits + 1 ELSE credits
  /\ UNCHANGED <<crit_ids, dropped_total, overflowed, closed, next_id>>

Close ==
  /\ ~closed
  /\ closed' = TRUE
  /\ UNCHANGED <<queue, crit_ids, taken, dropped_total, overflowed, credits, next_id>>

Next ==
  \/ \E critical \in BOOLEAN: PublishNonBlock(critical)
  \/ \E critical \in BOOLEAN: PublishBlock(critical)
  \/ Overflow
  \/ Take
  \/ Close

Spec == Init /\ [][Next]_vars

TypeOK ==
  /\ \A i \in 1..Len(queue): queue[i] \in 1..MaxItems
  /\ \A i \in crit_ids: i \in 1..MaxItems
  /\ \A i \in taken: i \in 1..MaxItems
  /\ dropped_total \in Nat
  /\ overflowed \in BOOLEAN
  /\ closed \in BOOLEAN
  /\ credits \in 0..CreditWindow
  /\ next_id \in 0..MaxItems

(* 关键帧：已发布的关键 id 要么还在队列里，要么已被消费者取走，绝不消失。 *)
CriticalNeverDropped ==
  crit_ids \subseteq (taken \cup {queue[i] : i \in 1..Len(queue)})

(* 已取走的帧不会再留在队列里。 *)
TakenNotQueued ==
  \A i \in 1..Len(queue): queue[i] \notin taken

(* 溢出必然伴随关闭。 *)
OverflowImpliesClosed == overflowed => closed

(* 队列长度受硬上限约束。 *)
QueueBound == Len(queue) <= HardLimit

(* 关闭是吸收态。 *)
ClosedSticky == [][closed => closed']_vars

(* 溢出标记只增不减。 *)
OverflowSticky == [][overflowed => overflowed']_vars

(* 关闭后不再接受投放。 *)
NoPublishAfterClose == [][closed => next_id' = next_id]_vars

(* 消费数据帧时信用只会持平或增加。 *)
TakeKeepsOrRaisesCredit == [][Len(queue) > 0 /\ queue' = Tail(queue)
                                     => credits' >= credits]_vars

====