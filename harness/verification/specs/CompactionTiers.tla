---------------------------- MODULE CompactionTiers ----------------------------
(*
 * C7/C8 compaction tier trigger matrix + auto circuit breaker.
 *
 * Mapping:
 *   - context/_core.py: micro clears old tool results; auto uses the threshold
 *     and consecutive-failure breaker; to_fit is the overflow fallback.
 *   - compaction_levels.choose_compaction_level implements the deterministic
 *     precedence manual > overflow > micro > auto > none.
 *   - manual_compact reuses compact_messages without another implementation.
 *
 * Safety properties:
 *   AUTOSOLO_NOT_OPEN   auto tier never starts while the breaker is open.
 *   BREAKER_THRESHOLD   an open breaker has at least MaxFailures counted failures.
 *   FAILURES_BOUNDED    failure counter never exceeds MaxFailures.
 *   TIER_EXCLUSIVE      at most one tier is active in a state (single level var).
 * ---------------------------------------------------------------------------
 *)
EXTENDS Naturals, TLC

CONSTANT MaxFailures

VARIABLES level, failures, circuitOpen

vars == <<level, failures, circuitOpen>>

Init ==
    /\ level = "idle"
    /\ failures = 0
    /\ circuitOpen = FALSE

ChooseMicro ==
    /\ level = "idle"
    /\ level' = "micro"
    /\ UNCHANGED <<failures, circuitOpen>>

ChooseAuto ==
    /\ level = "idle"
    /\ circuitOpen = FALSE
    /\ level' = "auto"
    /\ UNCHANGED <<failures, circuitOpen>>

ChooseManual ==
    /\ level = "idle"
    /\ level' = "manual"
    /\ UNCHANGED <<failures, circuitOpen>>

ChooseOverflow ==
    /\ level = "idle"
    /\ level' = "overflow"
    /\ UNCHANGED <<failures, circuitOpen>>

FailAuto ==
    /\ level = "auto"
    /\ failures < MaxFailures
    /\ level' = "idle"
    /\ failures' = failures + 1
    /\ circuitOpen' = (failures + 1 >= MaxFailures)

SucceedAuto ==
    /\ level = "auto"
    /\ level' = "idle"
    /\ failures' = 0
    /\ UNCHANGED <<circuitOpen>>

ReturnIdle ==
    /\ level /= "idle"
    /\ level /= "auto"
    /\ level' = "idle"
    /\ UNCHANGED <<failures, circuitOpen>>

Next ==
    \/ ChooseMicro
    \/ ChooseAuto
    \/ ChooseManual
    \/ ChooseOverflow
    \/ FailAuto
    \/ SucceedAuto
    \/ ReturnIdle

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ level \in {"idle", "micro", "auto", "manual", "overflow"}
    /\ failures \in 0..MaxFailures
    /\ circuitOpen \in BOOLEAN

AutoNotOpen == (level = "auto") => (circuitOpen = FALSE)

BreakerThreshold == circuitOpen => (failures >= MaxFailures)

FailuresBounded == failures <= MaxFailures

TierExclusive == level \in {"idle", "micro", "auto", "manual", "overflow"}

=============================================================================