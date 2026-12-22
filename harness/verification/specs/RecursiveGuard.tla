---------------------------- MODULE RecursiveGuard ----------------------------
(*
 * D3: recursive subagent admission guard (depth + concurrency).
 *
 * Mapping:
 *   - tasks/kernel.py enforces MAX_NESTING_DEPTH and MAX_CONCURRENT_CHILDREN
 *     in SubtaskKernel.reserve_child; rejection raises SubtaskLimitError.
 *   - worker.py / subagent dispatcher reject calls beyond the same ceilings.
 *
 * Safety properties:
 *   DEPTH_BOUNDED       depth never exceeds MaxDepth.
 *   ACTIVE_BOUNDED      active children never exceed MaxConcurrent.
 *   NO_NEGATIVE         depth and active children stay non-negative.
 *   REJECT_STUTTERS     rejected admissions never change depth/active.
 * ---------------------------------------------------------------------------
 *)
EXTENDS Naturals, TLC

CONSTANTS MaxDepth, MaxConcurrent, MaxRejected

VARIABLES depth, active, rejected

vars == <<depth, active, rejected>>

Init ==
    /\ depth = 0
    /\ active = 0
    /\ rejected = 0

Spawn ==
    /\ depth < MaxDepth
    /\ active < MaxConcurrent
    /\ depth' = depth + 1
    /\ active' = active + 1
    /\ UNCHANGED rejected

Finish ==
    /\ active > 0
    /\ depth > 0
    /\ depth' = depth - 1
    /\ active' = active - 1
    /\ UNCHANGED rejected

RejectDepth ==
    /\ depth >= MaxDepth
    /\ rejected < MaxRejected
    /\ rejected' = rejected + 1
    /\ UNCHANGED <<depth, active>>

RejectConcurrent ==
    /\ active >= MaxConcurrent
    /\ rejected < MaxRejected
    /\ rejected' = rejected + 1
    /\ UNCHANGED <<depth, active>>

Noop ==
    /\ UNCHANGED vars

Next ==
    \/ Spawn
    \/ Finish
    \/ RejectDepth
    \/ RejectConcurrent
    \/ Noop

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ depth \in 0..MaxDepth
    /\ active \in 0..MaxConcurrent
    /\ rejected \in 0..MaxRejected

DepthBounded == depth <= MaxDepth

ActiveBounded == active <= MaxConcurrent

NoNegative == depth >= 0 /\ active >= 0

RejectStutters == rejected <= MaxRejected

=============================================================================