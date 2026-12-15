---- MODULE CompactionRequestLifecycle ----
(*
 * Bounded lifecycle for one LLM context-compaction request.
 * The model covers admission, provider retries, cancellation/deadline,
 * provider result settlement, and terminal cleanup. It does not model summary
 * text, context folding, transport payload fields, persistence, or performance.
 *
 * Admission checks the stop flags, but a stop signal can arrive after the
 * reservation and before the provider call is sent. The model therefore allows
 * Dispatch after a stop signal; the result settles with the stop terminal
 * reason. It does not attempt to prove that no provider request can be sent
 * after a stop, because the implementation checks admission and dispatch in
 * two separate steps.
 *)
EXTENDS Naturals, TLC

CONSTANTS AttemptLimits, TokenLimits, RequestTokenCosts

Phases == {"uncalled", "reserved", "in_flight", "success", "failure",
           "cancelled", "deadline", "settled"}
TerminalReasons == {"none", "success", "provider_failure", "budget",
                    "cancelled", "deadline"}

VARIABLES
    phase,
    attemptLimit,
    tokenLimit,
    requestTokenCost,
    attemptsUsed,
    providerRequests,
    tokensUsed,
    tokensReserved,
    budgetActive,
    settlementCount,
    cancelRequested,
    deadlineReached,
    stopRequestCount,
    terminalReason,
    usageKnown,
    actualUsage

vars == <<phase, attemptLimit, tokenLimit, requestTokenCost, attemptsUsed,
          providerRequests, tokensUsed, tokensReserved, budgetActive,
          settlementCount, cancelRequested, deadlineReached,
          stopRequestCount, terminalReason, usageKnown, actualUsage>>

Init ==
    /\ phase = "uncalled"
    /\ attemptLimit \in AttemptLimits
    /\ tokenLimit \in TokenLimits
    /\ requestTokenCost \in RequestTokenCosts
    /\ attemptsUsed = 0
    /\ providerRequests = 0
    /\ tokensUsed = 0
    /\ tokensReserved = 0
    /\ budgetActive = FALSE
    /\ settlementCount = 0
    /\ cancelRequested = FALSE
    /\ deadlineReached = FALSE
    /\ stopRequestCount = 0
    /\ terminalReason = "none"
    /\ usageKnown = FALSE
    /\ actualUsage = 0

CanAdmit ==
    /\ attemptsUsed < attemptLimit
    /\ tokensUsed + tokensReserved + requestTokenCost <= tokenLimit

Reserve ==
    /\ phase = "uncalled"
    /\ ~cancelRequested
    /\ ~deadlineReached
    /\ CanAdmit
    /\ phase' = "reserved"
    /\ attemptsUsed' = attemptsUsed + 1
    /\ tokensReserved' = tokensReserved + requestTokenCost
    /\ budgetActive' = TRUE
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost, providerRequests,
                    tokensUsed, settlementCount, cancelRequested,
                    deadlineReached, stopRequestCount, terminalReason,
                    usageKnown, actualUsage>>

RejectAdmission ==
    /\ phase = "uncalled"
    /\ ~cancelRequested
    /\ ~deadlineReached
    /\ ~CanAdmit
    /\ phase' = "failure"
    /\ budgetActive' = TRUE
    /\ terminalReason' = "budget"
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost,
                    attemptsUsed, providerRequests, tokensUsed, tokensReserved,
                    settlementCount, cancelRequested, deadlineReached,
                    stopRequestCount, usageKnown, actualUsage>>

SignalCancel ==
    /\ phase # "settled"
    /\ ~cancelRequested
    /\ cancelRequested' = TRUE
    /\ stopRequestCount' = providerRequests
    /\ UNCHANGED <<phase, attemptLimit, tokenLimit, requestTokenCost,
                    attemptsUsed, providerRequests, tokensUsed, tokensReserved,
                    budgetActive, settlementCount, deadlineReached,
                    terminalReason, usageKnown, actualUsage>>

SignalDeadline ==
    /\ phase # "settled"
    /\ ~deadlineReached
    /\ deadlineReached' = TRUE
    /\ stopRequestCount' = providerRequests
    /\ UNCHANGED <<phase, attemptLimit, tokenLimit, requestTokenCost,
                    attemptsUsed, providerRequests, tokensUsed, tokensReserved,
                    budgetActive, settlementCount, cancelRequested,
                    terminalReason, usageKnown, actualUsage>>

StopBeforeStart ==
    /\ phase = "uncalled"
    /\ (cancelRequested \/ deadlineReached)
    /\ phase' = IF deadlineReached THEN "deadline" ELSE "cancelled"
    /\ terminalReason' = IF deadlineReached THEN "deadline" ELSE "cancelled"
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost, attemptsUsed,
                    providerRequests, tokensUsed, tokensReserved, budgetActive,
                    settlementCount, cancelRequested, deadlineReached,
                    stopRequestCount, usageKnown, actualUsage>>

Dispatch ==
    /\ phase = "reserved"
    /\ phase' = "in_flight"
    /\ providerRequests' = providerRequests + 1
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost, attemptsUsed,
                    tokensUsed, tokensReserved, budgetActive, settlementCount,
                    cancelRequested, deadlineReached, stopRequestCount,
                    terminalReason, usageKnown, actualUsage>>

StopReserved ==
    /\ phase = "reserved"
    /\ (cancelRequested \/ deadlineReached)
    /\ phase' = IF deadlineReached THEN "deadline" ELSE "cancelled"
    /\ terminalReason' = IF deadlineReached THEN "deadline" ELSE "cancelled"
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost, attemptsUsed,
                    providerRequests, tokensUsed, tokensReserved, budgetActive,
                    settlementCount, cancelRequested, deadlineReached,
                    stopRequestCount, usageKnown, actualUsage>>

(* A single provider result or error can report usage even if a stop signal
 * arrived after dispatch. Multiple attempts make aggregate usage unknown
 * because the earlier attempt's usage is not returned. Known usage is bounded
 * by the reservation here; estimate underflow is outside this model.
 *)
ProviderSuccess ==
    /\ phase = "in_flight"
    /\ phase' = IF deadlineReached THEN "deadline"
                ELSE IF cancelRequested THEN "cancelled" ELSE "success"
    /\ terminalReason' = IF deadlineReached THEN "deadline"
                          ELSE IF cancelRequested THEN "cancelled" ELSE "success"
    /\ IF attemptsUsed > 1
          THEN /\ usageKnown' = FALSE
               /\ actualUsage' = 0
          ELSE /\ usageKnown' \in BOOLEAN
               /\ actualUsage' \in 0..requestTokenCost
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost, attemptsUsed,
                    providerRequests, tokensUsed, tokensReserved, budgetActive,
                    settlementCount, cancelRequested, deadlineReached,
                    stopRequestCount>>

ProviderFailure ==
    /\ phase = "in_flight"
    /\ phase' = IF deadlineReached THEN "deadline"
                ELSE IF cancelRequested THEN "cancelled" ELSE "failure"
    /\ terminalReason' = IF deadlineReached THEN "deadline"
                          ELSE IF cancelRequested THEN "cancelled"
                          ELSE "provider_failure"
    /\ IF attemptsUsed > 1
          THEN /\ usageKnown' = FALSE
               /\ actualUsage' = 0
          ELSE /\ usageKnown' \in BOOLEAN
               /\ actualUsage' \in 0..requestTokenCost
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost, attemptsUsed,
                    providerRequests, tokensUsed, tokensReserved, budgetActive,
                    settlementCount, cancelRequested, deadlineReached,
                    stopRequestCount>>

ResolveProvider == ProviderSuccess \/ ProviderFailure

RetryReserve ==
    /\ phase = "failure"
    /\ terminalReason = "provider_failure"
    /\ ~cancelRequested
    /\ ~deadlineReached
    /\ CanAdmit
    /\ phase' = "reserved"
    /\ attemptLimit' = attemptLimit
    /\ attemptsUsed' = attemptsUsed + 1
    /\ tokensReserved' = tokensReserved + requestTokenCost
    /\ terminalReason' = "none"
    /\ usageKnown' = FALSE
    /\ actualUsage' = 0
    /\ UNCHANGED <<tokenLimit, requestTokenCost, providerRequests, tokensUsed,
                    budgetActive, settlementCount, cancelRequested,
                    deadlineReached, stopRequestCount>>

Settle ==
    /\ phase \in {"success", "failure", "cancelled", "deadline"}
    /\ phase' = "settled"
    /\ IF budgetActive
          THEN /\ settlementCount' = settlementCount + 1
               /\ tokensUsed' = tokensUsed +
                    (IF usageKnown THEN actualUsage ELSE tokensReserved)
               /\ tokensReserved' = 0
               /\ budgetActive' = FALSE
          ELSE /\ settlementCount' = settlementCount
               /\ tokensUsed' = tokensUsed
               /\ tokensReserved' = tokensReserved
               /\ budgetActive' = FALSE
    /\ UNCHANGED <<attemptLimit, tokenLimit, requestTokenCost, attemptsUsed,
                    providerRequests, cancelRequested, deadlineReached,
                    stopRequestCount, terminalReason, usageKnown, actualUsage>>

Next ==
    \/ Reserve
    \/ RejectAdmission
    \/ SignalCancel
    \/ SignalDeadline
    \/ StopBeforeStart
    \/ Dispatch
    \/ StopReserved
    \/ ResolveProvider
    \/ RetryReserve
    \/ Settle

Spec ==
    Init
    /\ [][Next]_vars
    /\ WF_vars(Reserve)
    /\ WF_vars(RejectAdmission)
    /\ WF_vars(StopBeforeStart)
    /\ WF_vars(Dispatch)
    /\ WF_vars(StopReserved)
    /\ WF_vars(ResolveProvider)
    /\ WF_vars(RetryReserve)
    /\ WF_vars(Settle)

InvPhaseAllowed == phase \in Phases
InvAttemptBudget == attemptsUsed <= attemptLimit
InvTokenBudget == tokensUsed + tokensReserved <= tokenLimit
InvNonnegativeAccounting ==
    /\ attemptsUsed >= 0
    /\ providerRequests >= 0
    /\ tokensUsed >= 0
    /\ tokensReserved >= 0
InvSettlementAtMostOnce == settlementCount <= 1
InvSettledHasNoOpenReservation ==
    (phase = "settled") => (~budgetActive /\ tokensReserved = 0)
InvProviderRequestsWereAdmitted == providerRequests <= attemptsUsed

(* No stronger "provider never starts after stop" invariant holds: admission
   and dispatch are separate steps, so a reservation made before the stop can
   still be sent. InvProviderRequestsWereAdmitted is the guarantee the
   implementation actually provides. *)
InvPhaseMatchesReservation ==
    /\ (phase = "reserved" => budgetActive /\ tokensReserved > 0)
    /\ (phase = "in_flight" => budgetActive /\ providerRequests = attemptsUsed)
    /\ (phase \in {"success", "failure"} => budgetActive)
Termination == <> (phase = "settled")
====
