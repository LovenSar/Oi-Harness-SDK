---- MODULE SubagentBudgetRpcLifecycle ----
(***************************************************************************
 * Child budget RPCs bind attempt admission and token settlement to one
 * monotonic request id. A stale settlement cannot settle a later request.
 * Fencing conservatively charges an active request's reservation.
 *************************************************************************** *)
EXTENDS Naturals, FiniteSets, TLC

WorkerStates == {"running", "fenced", "terminated"}
RequestIds(MaxBudgetRequests) == 1..MaxBudgetRequests

CONSTANTS MaxAttempts, MaxTokens, TokenReservation,
          MaxBudgetRequests, MaxStaleSettlements

ASSUME MaxAttempts \in Nat
ASSUME MaxTokens \in Nat
ASSUME TokenReservation \in Nat
ASSUME MaxBudgetRequests \in Nat
ASSUME MaxStaleSettlements \in Nat

VARIABLES workerState,
          nextBudgetRequest,
          activeBudgetRequest,
          settledBudgetRequests,
          admittedRequestIds,
          parentAttempts,
          parentTokensUsed,
          knownTokensUsed,
          unknownTokensUsed,
          staleSettlementsRejected,
          attemptsAtFence

vars == <<workerState,
          nextBudgetRequest,
          activeBudgetRequest,
          settledBudgetRequests,
          admittedRequestIds,
          parentAttempts,
          parentTokensUsed,
          knownTokensUsed,
          unknownTokensUsed,
          staleSettlementsRejected,
          attemptsAtFence>>

Init ==
    /\ workerState = "running"
    /\ nextBudgetRequest = 0
    /\ activeBudgetRequest = 0
    /\ settledBudgetRequests = {}
    /\ admittedRequestIds = {}
    /\ parentAttempts = 0
    /\ parentTokensUsed = 0
    /\ knownTokensUsed = 0
    /\ unknownTokensUsed = 0
    /\ staleSettlementsRejected = 0
    /\ attemptsAtFence = 0

BeginBudgetRequest ==
    /\ workerState = "running"
    /\ activeBudgetRequest = 0
    /\ nextBudgetRequest < MaxBudgetRequests
    /\ parentTokensUsed + TokenReservation <= MaxTokens
    /\ nextBudgetRequest' = nextBudgetRequest + 1
    /\ activeBudgetRequest' = nextBudgetRequest + 1
    /\ UNCHANGED <<workerState, settledBudgetRequests, admittedRequestIds,
                   parentAttempts, parentTokensUsed, knownTokensUsed,
                   unknownTokensUsed, staleSettlementsRejected,
                   attemptsAtFence>>

AdmitProviderAttempt(requestId) ==
    /\ workerState = "running"
    /\ requestId = activeBudgetRequest
    /\ requestId \in RequestIds(MaxBudgetRequests)
    /\ requestId \notin settledBudgetRequests
    /\ parentAttempts < MaxAttempts
    /\ parentAttempts' = parentAttempts + 1
    /\ admittedRequestIds' = admittedRequestIds \cup {requestId}
    /\ UNCHANGED <<workerState, nextBudgetRequest, activeBudgetRequest,
                   settledBudgetRequests, parentTokensUsed, knownTokensUsed,
                   unknownTokensUsed, staleSettlementsRejected,
                   attemptsAtFence>>

SettleBudgetRequest(requestId, tokens) ==
    /\ workerState = "running"
    /\ requestId = activeBudgetRequest
    /\ requestId \in RequestIds(MaxBudgetRequests)
    /\ requestId \notin settledBudgetRequests
    /\ tokens \in 0..TokenReservation
    /\ activeBudgetRequest' = 0
    /\ settledBudgetRequests' = settledBudgetRequests \cup {requestId}
    /\ parentTokensUsed' = parentTokensUsed + tokens
    /\ knownTokensUsed' = knownTokensUsed + tokens
    /\ UNCHANGED <<workerState, nextBudgetRequest, admittedRequestIds,
                   parentAttempts, unknownTokensUsed,
                   staleSettlementsRejected, attemptsAtFence>>

RejectStaleSettlement(requestId, tokens) ==
    /\ workerState \in {"running", "fenced"}
    /\ requestId \in 0..MaxBudgetRequests
    /\ tokens \in 0..TokenReservation
    /\ (activeBudgetRequest = 0 \/ requestId # activeBudgetRequest
       \/ requestId \in settledBudgetRequests)
    /\ staleSettlementsRejected < MaxStaleSettlements
    /\ staleSettlementsRejected' = staleSettlementsRejected + 1
    /\ UNCHANGED <<workerState, nextBudgetRequest, activeBudgetRequest,
                   settledBudgetRequests, admittedRequestIds,
                   parentAttempts, parentTokensUsed, knownTokensUsed,
                   unknownTokensUsed, attemptsAtFence>>

Fence ==
    /\ workerState = "running"
    /\ workerState' = "fenced"
    /\ attemptsAtFence' = parentAttempts
    /\ IF activeBudgetRequest = 0
          THEN /\ activeBudgetRequest' = 0
               /\ UNCHANGED <<settledBudgetRequests, parentTokensUsed,
                              unknownTokensUsed>>
          ELSE /\ activeBudgetRequest' = 0
               /\ settledBudgetRequests' = settledBudgetRequests
                                                    \cup {activeBudgetRequest}
               /\ parentTokensUsed' = parentTokensUsed + TokenReservation
               /\ unknownTokensUsed' = unknownTokensUsed + TokenReservation
    /\ UNCHANGED <<nextBudgetRequest, admittedRequestIds, parentAttempts,
                   knownTokensUsed, staleSettlementsRejected>>

Terminate ==
    /\ workerState = "fenced"
    /\ workerState' = "terminated"
    /\ UNCHANGED <<nextBudgetRequest, activeBudgetRequest,
                   settledBudgetRequests, admittedRequestIds,
                   parentAttempts, parentTokensUsed, knownTokensUsed,
                   unknownTokensUsed, staleSettlementsRejected,
                   attemptsAtFence>>

Complete ==
    /\ workerState = "running"
    /\ activeBudgetRequest = 0
    /\ workerState' = "terminated"
    /\ attemptsAtFence' = parentAttempts
    /\ UNCHANGED <<nextBudgetRequest, activeBudgetRequest,
                   settledBudgetRequests, admittedRequestIds,
                   parentAttempts, parentTokensUsed, knownTokensUsed,
                   unknownTokensUsed, staleSettlementsRejected>>

Next ==
    \/ BeginBudgetRequest
    \/ \E requestId \in 0..MaxBudgetRequests : AdmitProviderAttempt(requestId)
    \/ \E requestId \in 0..MaxBudgetRequests :
          \E tokens \in 0..TokenReservation : SettleBudgetRequest(requestId, tokens)
    \/ \E requestId \in 0..MaxBudgetRequests :
          \E tokens \in 0..TokenReservation : RejectStaleSettlement(requestId, tokens)
    \/ Fence
    \/ Terminate
    \/ Complete

ResolveOpenRequest ==
    \/ Fence
    \/ \E requestId \in 0..MaxBudgetRequests :
          \E tokens \in 0..TokenReservation : SettleBudgetRequest(requestId, tokens)

Spec == Init /\ [][Next]_vars
FairSpec == Spec /\ WF_vars(ResolveOpenRequest)

TypeOK ==
    /\ workerState \in WorkerStates
    /\ nextBudgetRequest \in 0..MaxBudgetRequests
    /\ activeBudgetRequest \in 0..MaxBudgetRequests
    /\ settledBudgetRequests \in SUBSET RequestIds(MaxBudgetRequests)
    /\ admittedRequestIds \in SUBSET RequestIds(MaxBudgetRequests)
    /\ parentAttempts \in 0..MaxAttempts
    /\ parentTokensUsed \in 0..MaxTokens
    /\ knownTokensUsed \in 0..MaxTokens
    /\ unknownTokensUsed \in 0..MaxTokens
    /\ staleSettlementsRejected \in 0..MaxStaleSettlements
    /\ attemptsAtFence \in 0..MaxAttempts

InvActiveRequestWasIssued ==
    activeBudgetRequest = 0 \/ activeBudgetRequest <= nextBudgetRequest

InvActiveRequestNotSettled ==
    activeBudgetRequest = 0 \/ activeBudgetRequest \notin settledBudgetRequests

InvRequestIdsAccountedFor ==
    nextBudgetRequest = Cardinality(settledBudgetRequests)
        + IF activeBudgetRequest = 0 THEN 0 ELSE 1

InvAttemptsWithinParentBudget == parentAttempts <= MaxAttempts
InvTokensWithinParentBudget == parentTokensUsed <= MaxTokens
InvTokenChargeAccounting == parentTokensUsed = knownTokensUsed + unknownTokensUsed
InvFencedAdmissionsStop ==
    workerState \in {"fenced", "terminated"} => parentAttempts = attemptsAtFence

PropOpenRequestEventuallyResolves ==
    activeBudgetRequest # 0 ~> (activeBudgetRequest = 0)

====
