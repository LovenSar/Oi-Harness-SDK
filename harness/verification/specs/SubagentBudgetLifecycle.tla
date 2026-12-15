---- MODULE SubagentBudgetLifecycle ----
(***************************************************************************
 * Parent and child model-request budgets share one admission ledger.
 *
 * This model separates the parent's consumed attempts/tokens from ceilings
 * reserved for active children. A child request consumes one parent attempt
 * before it starts. Settled token usage moves from the child's reservation to
 * the parent total; a crashed child without a trustworthy receipt is charged its
 * remaining reservation. A needs_reconciliation child keeps unresolved quota
 * reserved until external reconciliation. Parent and child token use is abstracted
 * as exact and no larger than its admitted reservation.  Provider usage above
 * its estimate remains an implementation boundary, as in CompactionRequestLifecycle.
 *************************************************************************** *)
EXTENDS Naturals, FiniteSets, TLC

Children == {1, 2}
ChildStates == {"absent", "running", "completed", "unknown",
               "needs_reconciliation"}
TerminalChildStates == {"completed", "unknown", "needs_reconciliation"}

CONSTANTS MaxAttempts, MaxTokens, ChildAttemptCap, ChildTokenCap,
          ParentTokenReservation, ParentTokenUsage

ASSUME MaxAttempts \in Nat
ASSUME MaxTokens \in Nat
ASSUME ChildAttemptCap \in Nat
ASSUME ChildTokenCap \in Nat
ASSUME ParentTokenReservation \in Nat
ASSUME ParentTokenUsage \in Nat
ASSUME ParentTokenUsage <= ParentTokenReservation

Min(a, b) == IF a <= b THEN a ELSE b

VARIABLES parentAttemptsUsed,
          parentTokensUsed,
          parentTokensReserved,
          childStatus,
          childAttemptGrant,
          childAttemptsReserved,
          childAttemptsAdmitted,
          childAttemptsReleased,
          childAttemptsForfeited,
          childTokenGrant,
          childTokensReserved,
          childTokensCharged,
          childTokensReleased,
          childTokensForfeited

vars == <<parentAttemptsUsed,
          parentTokensUsed,
          parentTokensReserved,
          childStatus,
          childAttemptGrant,
          childAttemptsReserved,
          childAttemptsAdmitted,
          childAttemptsReleased,
          childAttemptsForfeited,
          childTokenGrant,
          childTokensReserved,
          childTokensCharged,
          childTokensReleased,
          childTokensForfeited>>

TotalAttemptsReserved ==
    childAttemptsReserved[1] + childAttemptsReserved[2]

TotalTokensReserved ==
    childTokensReserved[1] + childTokensReserved[2]

Init ==
    /\ parentAttemptsUsed = 0
    /\ parentTokensUsed = 0
    /\ parentTokensReserved = 0
    /\ childStatus = [c \in Children |-> "absent"]
    /\ childAttemptGrant = [c \in Children |-> 0]
    /\ childAttemptsReserved = [c \in Children |-> 0]
    /\ childAttemptsAdmitted = [c \in Children |-> 0]
    /\ childAttemptsReleased = [c \in Children |-> 0]
    /\ childAttemptsForfeited = [c \in Children |-> 0]
    /\ childTokenGrant = [c \in Children |-> 0]
    /\ childTokensReserved = [c \in Children |-> 0]
    /\ childTokensCharged = [c \in Children |-> 0]
    /\ childTokensReleased = [c \in Children |-> 0]
    /\ childTokensForfeited = [c \in Children |-> 0]

Spawn(c) ==
    LET availableAttempts == MaxAttempts - parentAttemptsUsed - TotalAttemptsReserved
        availableTokens == MaxTokens - parentTokensUsed - parentTokensReserved
                           - TotalTokensReserved
        attemptGrant == Min(ChildAttemptCap, availableAttempts)
        tokenGrant == Min(ChildTokenCap, availableTokens)
    IN
        /\ c \in Children
        /\ childStatus[c] = "absent"
        /\ availableAttempts >= 0
        /\ availableTokens >= 0
        /\ childStatus' = [childStatus EXCEPT ![c] = "running"]
        /\ childAttemptGrant' = [childAttemptGrant EXCEPT ![c] = attemptGrant]
        /\ childAttemptsReserved' = [childAttemptsReserved EXCEPT ![c] = attemptGrant]
        /\ childAttemptsAdmitted' = [childAttemptsAdmitted EXCEPT ![c] = 0]
        /\ childAttemptsReleased' = [childAttemptsReleased EXCEPT ![c] = 0]
        /\ childAttemptsForfeited' = [childAttemptsForfeited EXCEPT ![c] = 0]
        /\ childTokenGrant' = [childTokenGrant EXCEPT ![c] = tokenGrant]
        /\ childTokensReserved' = [childTokensReserved EXCEPT ![c] = tokenGrant]
        /\ childTokensCharged' = [childTokensCharged EXCEPT ![c] = 0]
        /\ childTokensReleased' = [childTokensReleased EXCEPT ![c] = 0]
        /\ childTokensForfeited' = [childTokensForfeited EXCEPT ![c] = 0]
        /\ UNCHANGED <<parentAttemptsUsed, parentTokensUsed,
                       parentTokensReserved>>

ParentStart ==
    /\ parentTokensReserved = 0
    /\ parentAttemptsUsed + TotalAttemptsReserved < MaxAttempts
    /\ parentTokensUsed + parentTokensReserved + TotalTokensReserved
         + ParentTokenReservation <= MaxTokens
    /\ parentAttemptsUsed' = parentAttemptsUsed + 1
    /\ parentTokensReserved' = ParentTokenReservation
    /\ UNCHANGED <<parentTokensUsed, childStatus, childAttemptGrant,
                   childAttemptsReserved, childAttemptsAdmitted,
                   childAttemptsReleased, childAttemptsForfeited,
                   childTokenGrant, childTokensReserved, childTokensCharged,
                   childTokensReleased, childTokensForfeited>>

ParentSettle ==
    /\ parentTokensReserved = ParentTokenReservation
    /\ parentTokensReserved' = 0
    /\ parentTokensUsed' = parentTokensUsed + ParentTokenUsage
    /\ UNCHANGED <<parentAttemptsUsed, childStatus, childAttemptGrant,
                   childAttemptsReserved, childAttemptsAdmitted,
                   childAttemptsReleased, childAttemptsForfeited,
                   childTokenGrant, childTokensReserved, childTokensCharged,
                   childTokensReleased, childTokensForfeited>>

ChildAttempt(c) ==
    /\ c \in Children
    /\ childStatus[c] = "running"
    /\ childAttemptsReserved[c] > 0
    /\ parentAttemptsUsed' = parentAttemptsUsed + 1
    /\ childAttemptsReserved' = [childAttemptsReserved EXCEPT ![c] = @ - 1]
    /\ childAttemptsAdmitted' = [childAttemptsAdmitted EXCEPT ![c] = @ + 1]
    /\ UNCHANGED <<parentTokensUsed, parentTokensReserved, childStatus,
                   childAttemptGrant, childAttemptsReleased,
                   childAttemptsForfeited, childTokenGrant,
                   childTokensReserved, childTokensCharged,
                   childTokensReleased, childTokensForfeited>>

ChildSettleTokens(c, amount) ==
    /\ c \in Children
    /\ childStatus[c] = "running"
    /\ amount \in 1..childTokensReserved[c]
    /\ parentTokensUsed' = parentTokensUsed + amount
    /\ childTokensReserved' = [childTokensReserved EXCEPT ![c] = @ - amount]
    /\ childTokensCharged' = [childTokensCharged EXCEPT ![c] = @ + amount]
    /\ UNCHANGED <<parentAttemptsUsed, parentTokensReserved, childStatus,
                   childAttemptGrant, childAttemptsReserved,
                   childAttemptsAdmitted, childAttemptsReleased,
                   childAttemptsForfeited, childTokenGrant,
                   childTokensReleased, childTokensForfeited>>

Complete(c) ==
    /\ c \in Children
    /\ childStatus[c] = "running"
    /\ childStatus' = [childStatus EXCEPT ![c] = "completed"]
    /\ childAttemptsReleased' = [childAttemptsReleased EXCEPT
                                   ![c] = @ + childAttemptsReserved[c]]
    /\ childAttemptsReserved' = [childAttemptsReserved EXCEPT ![c] = 0]
    /\ childTokensReleased' = [childTokensReleased EXCEPT
                                 ![c] = @ + childTokensReserved[c]]
    /\ childTokensReserved' = [childTokensReserved EXCEPT ![c] = 0]
    /\ UNCHANGED <<parentAttemptsUsed, parentTokensUsed, parentTokensReserved,
                   childAttemptGrant, childAttemptsAdmitted,
                   childAttemptsForfeited, childTokenGrant,
                   childTokensCharged, childTokensForfeited>>

NeedReconciliation(c) ==
    /\ c \in Children
    /\ childStatus[c] = "running"
    /\ childStatus' = [childStatus EXCEPT ![c] = "needs_reconciliation"]
    /\ UNCHANGED <<parentAttemptsUsed, parentTokensUsed, parentTokensReserved,
                   childAttemptGrant, childAttemptsReserved,
                   childAttemptsAdmitted, childAttemptsReleased,
                   childAttemptsForfeited, childTokenGrant,
                   childTokensReserved, childTokensCharged,
                   childTokensReleased, childTokensForfeited>>

CrashUnknown(c) ==
    /\ c \in Children
    /\ childStatus[c] = "running"
    /\ childStatus' = [childStatus EXCEPT ![c] = "unknown"]
    /\ parentAttemptsUsed' = parentAttemptsUsed + childAttemptsReserved[c]
    /\ childAttemptsForfeited' = [childAttemptsForfeited EXCEPT
                                    ![c] = @ + childAttemptsReserved[c]]
    /\ childAttemptsReserved' = [childAttemptsReserved EXCEPT ![c] = 0]
    /\ parentTokensUsed' = parentTokensUsed + childTokensReserved[c]
    /\ childTokensForfeited' = [childTokensForfeited EXCEPT
                                  ![c] = @ + childTokensReserved[c]]
    /\ childTokensReserved' = [childTokensReserved EXCEPT ![c] = 0]
    /\ UNCHANGED <<parentTokensReserved, childAttemptGrant,
                   childAttemptsAdmitted, childAttemptsReleased,
                   childTokenGrant, childTokensCharged,
                   childTokensReleased>>

Next ==
    \/ ParentStart
    \/ ParentSettle
    \/ \E c \in Children : Spawn(c)
    \/ \E c \in Children : ChildAttempt(c)
    \/ \E c \in Children : \E amount \in 1..ChildTokenCap :
           ChildSettleTokens(c, amount)
    \/ \E c \in Children : Complete(c)
    \/ \E c \in Children : NeedReconciliation(c)
    \/ \E c \in Children : CrashUnknown(c)

ChildProgress(c) ==
    \/ ChildAttempt(c)
    \/ \E amount \in 1..ChildTokenCap : ChildSettleTokens(c, amount)
    \/ Complete(c)
    \/ NeedReconciliation(c)
    \/ CrashUnknown(c)

Spec == Init /\ [][Next]_vars
FairSpec == Spec /\ \A c \in Children : WF_vars(ChildProgress(c))

InvAttemptBudget ==
    parentAttemptsUsed + TotalAttemptsReserved <= MaxAttempts

InvTokenBudget ==
    parentTokensUsed + parentTokensReserved + TotalTokensReserved <= MaxTokens

InvAttemptReservationAccounting ==
    \A c \in Children : childAttemptGrant[c] =
        childAttemptsAdmitted[c] + childAttemptsReserved[c]
        + childAttemptsReleased[c] + childAttemptsForfeited[c]

InvTokenReservationAccounting ==
    \A c \in Children : childTokenGrant[c] =
        childTokensCharged[c] + childTokensReserved[c]
        + childTokensReleased[c] + childTokensForfeited[c]

InvResolvedQuotaReleased ==
    \A c \in Children : childStatus[c] \in {"completed", "unknown"} =>
        childAttemptsReserved[c] = 0 /\ childTokensReserved[c] = 0

InvReconciliationNotForfeited ==
    \A c \in Children : childStatus[c] = "needs_reconciliation" =>
        childAttemptsForfeited[c] = 0 /\ childTokensForfeited[c] = 0

InvCountersNonnegative ==
    /\ parentAttemptsUsed \in 0..MaxAttempts
    /\ parentTokensUsed \in 0..MaxTokens
    /\ parentTokensReserved \in {0, ParentTokenReservation}
    /\ \A c \in Children :
         /\ childAttemptsReserved[c] \in 0..ChildAttemptCap
         /\ childAttemptsAdmitted[c] \in 0..ChildAttemptCap
         /\ childTokensReserved[c] \in 0..ChildTokenCap
         /\ childTokensCharged[c] \in 0..ChildTokenCap
         /\ childStatus[c] \in ChildStates

PropEveryStartedChildTerminates ==
    \A c \in Children :
        (childStatus[c] = "running") ~>
            (childStatus[c] \in TerminalChildStates)

====
