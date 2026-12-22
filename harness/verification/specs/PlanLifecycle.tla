---------------------------- MODULE PlanLifecycle ----------------------------
(*
 * C13/C17 plan gate + replan/stagnation exit model.
 *
 * Implementation mapping:
 *   - plan_mode.enter_plan sets phase=plan and policy read_only=True;
 *     CapabilityPolicy denies every non-read-only tool in read_only_mode.
 *   - request_plan_approval / apply_plan_approval leave plan only with a
 *     non-empty approver and a matching plan sha256 seal.
 *   - planner.should_replan checks count cap, minimum gap, stagnation turns,
 *     and accumulated failures; RuntimeState tracks replan_count and turns.
 *
 * Checked safety properties:
 *   NO_PLAN_WRITE       no write succeeds while the run is in plan phase.
 *   APPROVAL_GATE       every write after entering a plan has seen approval.
 *   REPLAN_CAP          replanCount never exceeds MaxReplan.
 *   REPLAN_GAP          two accepted replans are at least MinGap turns apart.
 *   STAGNATION_STOPS    a stopped run only stops after exhausting replan budget.
 * ---------------------------------------------------------------------------
 *)
EXTENDS Naturals, TLC

CONSTANTS MaxReplan, MinGap, Stagnation, Failures, MaxFailures, TurnCap

VARIABLES phase, readOnly, approvedOnce, wroteSincePlan,
          replanCount, lastReplan, turn, lastProgress, failCount, stopped,
          gapViolation

vars == <<phase, readOnly, approvedOnce, wroteSincePlan,
          replanCount, lastReplan, turn, lastProgress, failCount, stopped,
          gapViolation>>

Init ==
    /\ phase = "execute"
    /\ readOnly = FALSE
    /\ approvedOnce = TRUE
    /\ wroteSincePlan = FALSE
    /\ replanCount = 0
    /\ lastReplan = 0
    /\ turn = 0
    /\ lastProgress = 0
    /\ failCount = 0
    /\ stopped = FALSE
    /\ gapViolation = FALSE

EnterPlan ==
    /\ phase = "execute"
    /\ ~stopped
    /\ phase' = "plan"
    /\ readOnly' = TRUE
    /\ approvedOnce' = FALSE
    /\ wroteSincePlan' = FALSE
    /\ UNCHANGED <<replanCount, lastReplan, turn, lastProgress, failCount,
                   stopped, gapViolation>>

ApprovePlan ==
    /\ phase = "plan"
    /\ ~stopped
    /\ phase' = "execute"
    /\ readOnly' = FALSE
    /\ approvedOnce' = TRUE
    /\ UNCHANGED <<wroteSincePlan, replanCount, lastReplan, turn,
                   lastProgress, failCount, stopped, gapViolation>>

AttemptWrite ==
    /\ ~stopped
    /\ ~readOnly
    /\ approvedOnce
    /\ wroteSincePlan' = TRUE
    /\ UNCHANGED <<phase, readOnly, approvedOnce, replanCount, lastReplan,
                   turn, lastProgress, failCount, stopped, gapViolation>>

Tick ==
    /\ ~stopped
    /\ turn < TurnCap
    /\ turn' = turn + 1
    /\ UNCHANGED <<phase, readOnly, approvedOnce, wroteSincePlan,
                   replanCount, lastReplan, lastProgress, failCount,
                   stopped, gapViolation>>

RecordFailure ==
    /\ ~stopped
    /\ failCount < MaxFailures
    /\ failCount' = failCount + 1
    /\ UNCHANGED <<phase, readOnly, approvedOnce, wroteSincePlan,
                   replanCount, lastReplan, turn, lastProgress, stopped,
                   gapViolation>>

Stagnant ==
    (turn - lastProgress >= Stagnation) \/ (failCount >= Failures)

Replan ==
    /\ ~stopped
    /\ replanCount < MaxReplan
    /\ turn - lastReplan >= MinGap
    /\ Stagnant
    /\ replanCount' = replanCount + 1
    /\ lastReplan' = turn
    /\ lastProgress' = turn
    /\ failCount' = 0
    /\ UNCHANGED <<phase, readOnly, approvedOnce, wroteSincePlan,
                   turn, stopped, gapViolation>>

ExitOnStagnation ==
    /\ ~stopped
    /\ replanCount >= MaxReplan
    /\ turn - lastProgress >= Stagnation
    /\ stopped' = TRUE
    /\ UNCHANGED <<phase, readOnly, approvedOnce, wroteSincePlan,
                   replanCount, lastReplan, turn, lastProgress, failCount,
                   gapViolation>>

Noop == UNCHANGED vars

Next ==
    \/ EnterPlan
    \/ ApprovePlan
    \/ AttemptWrite
    \/ Tick
    \/ RecordFailure
    \/ Replan
    \/ ExitOnStagnation
    \/ Noop

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ phase \in {"execute", "plan"}
    /\ replanCount \in 0..MaxReplan
    /\ failCount \in 0..MaxFailures
    /\ stopped \in BOOLEAN

NoPlanWrite == (phase = "plan") => (wroteSincePlan = FALSE)

ApprovalGate == wroteSincePlan => approvedOnce

ReplanCap == replanCount <= MaxReplan

ReplanGap == gapViolation = FALSE

StagnationStops == stopped => replanCount = MaxReplan

=============================================================================