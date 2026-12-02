---- MODULE AsyncSubagentBridgeLifecycle ----
(*
 * Run-scoped, model-facing handle lifecycle for asynchronous chat subagents.
 *
 * Implementation mapping:
 *   - SubagentBridge.start / WebSubagentBridge.start call dispatch_async and
 *     retain the future by child_id.
 *   - subagent_result polls done() and returns either running or the receipt.
 *   - subagent_cancel signals one child.
 *   - finish_run closes children on an escalating ladder: request cancellation,
 *     wait a bounded cooperative grace, force-abort the in-flight provider read,
 *     wait a bounded forced grace, then abandon the child and seal it off from
 *     the parent budget and journal. It then clears the run-scoped handle table
 *     before the next parent run can bind a budget.
 *   - local Chat.cancel / web stop_run and child start share the parent lock, so
 *     start admission linearizes before cancellation or is rejected afterward.
 *
 * What this model covers, and what it deliberately does not:
 *
 * ``childState`` is the PARENT-OBSERVABLE state of a child. ``"abandoned"``
 * means the parent stopped waiting, fenced the child budget and journal, and
 * recorded whether a parent-owned callback or an in-flight journal write has an
 * unknown outcome. A pending write may finish after the bounded seal wait, but
 * no new write can start; that uncertainty is surfaced as reconciliation.
 * Process-supervised bridges also terminate and reap the worker process tree.
 *
 * Escalation is therefore a PARENT action. The earlier version of this module
 * assumed ``WF_vars(ResolveChild(child))``, i.e. that a child eventually
 * completes, fails or observes cancellation. That assumption is precisely what
 * a non-cooperative child violates, so it excluded the ASYNC-CLOSE-001
 * execution from the model and left termination unproven for it. The fairness
 * assumptions now sit on the parent's own escalation steps, so ``Termination``
 * holds for an arbitrarily uncooperative child.
 *
 * This model tracks a pending journal write only as an unknown side effect; it
 * does not model SQLite transactions, provider timeouts, token accounting, UI
 * delivery or the OS containment API. SubtaskLifecycle covers child receipts;
 * SubagentProcessLifecycle covers worker process containment and reaping.
 *)
EXTENDS FiniteSets, TLC

CONSTANT Children

ParentStates == {"active", "closing", "closed"}
ChildStates == {"absent", "running", "completed", "failed", "cancelled", "abandoned"}
TerminalChildStates == {"completed", "failed", "cancelled", "abandoned"}
ObservedStates == {"none"} \cup ChildStates

VARIABLES parentState, childState, handles, cancelRequested, forceRequested, observed,
          journalSealed, activeJournalWrites, sideEffectUnknown, quotaReserved
vars == <<parentState, childState, handles, cancelRequested, forceRequested, observed,
          journalSealed, activeJournalWrites, sideEffectUnknown, quotaReserved>>

Init ==
    /\ parentState = "active"
    /\ childState = [child \in Children |-> "absent"]
    /\ handles = {}
    /\ cancelRequested = {}
    /\ forceRequested = {}
    /\ observed = [child \in Children |-> "none"]
    /\ journalSealed = [child \in Children |-> TRUE]
    /\ activeJournalWrites = {}
    /\ sideEffectUnknown = {}
    /\ quotaReserved = [child \in Children |-> FALSE]

Start(child) ==
    /\ parentState = "active"
    /\ child \in Children
    /\ childState[child] = "absent"
    /\ childState' = [childState EXCEPT ![child] = "running"]
    /\ handles' = handles \cup {child}
    /\ journalSealed' = [journalSealed EXCEPT ![child] = FALSE]
    /\ activeJournalWrites' = activeJournalWrites \ {child}
    /\ sideEffectUnknown' = sideEffectUnknown \ {child}
    /\ quotaReserved' = [quotaReserved EXCEPT ![child] = TRUE]
    /\ UNCHANGED <<parentState, cancelRequested, forceRequested, observed>>

Complete(child) ==
    /\ childState[child] = "running"
    /\ child \notin activeJournalWrites
    /\ childState' = [childState EXCEPT ![child] = "completed"]
    /\ journalSealed' = [journalSealed EXCEPT ![child] = TRUE]
    /\ quotaReserved' = [quotaReserved EXCEPT ![child] = FALSE]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested,
                   observed, activeJournalWrites, sideEffectUnknown>>

Fail(child) ==
    /\ childState[child] = "running"
    /\ child \notin activeJournalWrites
    /\ childState' = [childState EXCEPT ![child] = "failed"]
    /\ journalSealed' = [journalSealed EXCEPT ![child] = TRUE]
    /\ quotaReserved' = [quotaReserved EXCEPT ![child] = FALSE]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested,
                   observed, activeJournalWrites, sideEffectUnknown>>

ResolveCancel(child) ==
    /\ childState[child] = "running"
    /\ child \in cancelRequested
    /\ child \notin activeJournalWrites
    /\ childState' = [childState EXCEPT ![child] = "cancelled"]
    /\ journalSealed' = [journalSealed EXCEPT ![child] = TRUE]
    /\ quotaReserved' = [quotaReserved EXCEPT ![child] = FALSE]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested,
                   observed, activeJournalWrites, sideEffectUnknown>>

BeginJournalWrite(child) ==
    /\ childState[child] = "running"
    /\ ~journalSealed[child]
    /\ child \notin activeJournalWrites
    /\ activeJournalWrites' = activeJournalWrites \cup {child}
    /\ UNCHANGED <<parentState, childState, handles, cancelRequested,
                   forceRequested, observed, journalSealed, sideEffectUnknown,
                   quotaReserved>>

FinishJournalWrite(child) ==
    /\ child \in activeJournalWrites
    /\ activeJournalWrites' = activeJournalWrites \ {child}
    /\ UNCHANGED <<parentState, childState, handles, cancelRequested,
                   forceRequested, observed, journalSealed, sideEffectUnknown,
                   quotaReserved>>

CancelChild(child) ==
    /\ parentState # "closed"
    /\ child \in handles
    /\ childState[child] = "running"
    /\ child \notin cancelRequested
    /\ cancelRequested' = cancelRequested \cup {child}
    /\ UNCHANGED <<parentState, childState, handles, forceRequested, observed,
                   journalSealed, activeJournalWrites, sideEffectUnknown, quotaReserved>>

BeginClose ==
    /\ parentState = "active"
    /\ parentState' = "closing"
    /\ cancelRequested' = cancelRequested \cup
         {child \in Children : childState[child] = "running"}
    /\ UNCHANGED <<childState, handles, forceRequested, observed,
                   journalSealed, activeJournalWrites, sideEffectUnknown, quotaReserved>>

\* Rung 2: the cooperative grace expired, so the parent force-aborts the
\* child's in-flight provider read instead of only asking it to stop.
Escalate(child) ==
    /\ parentState = "closing"
    /\ childState[child] = "running"
    /\ child \in cancelRequested
    /\ child \notin forceRequested
    /\ forceRequested' = forceRequested \cup {child}
    /\ UNCHANGED <<parentState, childState, handles, cancelRequested, observed,
                   journalSealed, activeJournalWrites, sideEffectUnknown, quotaReserved>>

\* Rung 3: the forced grace also expired, so the parent stops waiting. The child
\* becomes "abandoned" and no new journal write may begin. A write already inside
\* the store can outlive the bounded seal wait; that child is marked unknown.
Abandon(child) ==
    /\ parentState = "closing"
    /\ childState[child] = "running"
    /\ child \in forceRequested
    /\ childState' = [childState EXCEPT ![child] = "abandoned"]
    /\ journalSealed' = [journalSealed EXCEPT ![child] = TRUE]
    /\ sideEffectUnknown' =
         (IF child \in activeJournalWrites
          THEN sideEffectUnknown \cup {child}
          ELSE sideEffectUnknown)
    /\ quotaReserved' = [quotaReserved EXCEPT ![child] =
         (child \in activeJournalWrites)]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested,
                   observed, activeJournalWrites>>

Poll(child) ==
    /\ child \in handles
    /\ observed' = [observed EXCEPT ![child] = childState[child]]
    /\ UNCHANGED <<parentState, childState, handles, cancelRequested, forceRequested,
                   journalSealed, activeJournalWrites, sideEffectUnknown, quotaReserved>>

FinishClose ==
    /\ parentState = "closing"
    /\ \A child \in Children : childState[child] # "running"
    /\ parentState' = "closed"
    /\ handles' = {}
    /\ cancelRequested' = {}
    /\ forceRequested' = {}
    /\ observed' = [child \in Children |-> "none"]
    /\ journalSealed' = [child \in Children |-> TRUE]
    /\ UNCHANGED <<childState, activeJournalWrites, sideEffectUnknown,
                   quotaReserved>>

ResolveChild(child) == Complete(child) \/ Fail(child) \/ ResolveCancel(child)

Next ==
    \/ \E child \in Children : Start(child)
    \/ \E child \in Children : ResolveChild(child)
    \/ \E child \in Children : BeginJournalWrite(child)
    \/ \E child \in Children : FinishJournalWrite(child)
    \/ \E child \in Children : CancelChild(child)
    \/ BeginClose
    \/ \E child \in Children : Escalate(child)
    \/ \E child \in Children : Abandon(child)
    \/ \E child \in Children : Poll(child)
    \/ FinishClose

\* Fairness sits on the parent's escalation ladder, not on the child. No child
\* cooperation is assumed, so Termination holds for an arbitrarily stubborn
\* child; ResolveChild stays enabled so cooperative children stay modelled.
Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ \A child \in Children : WF_vars(Escalate(child))
    /\ \A child \in Children : WF_vars(Abandon(child))
    /\ WF_vars(FinishClose)

InvParentState == parentState \in ParentStates
InvChildState == \A child \in Children : childState[child] \in ChildStates
InvJournalState ==
    /\ \A child \in Children : journalSealed[child] \in BOOLEAN
    /\ activeJournalWrites \subseteq Children
    /\ sideEffectUnknown \subseteq Children
    /\ \A child \in Children : quotaReserved[child] \in BOOLEAN
InvHandlesAreStarted ==
    IF parentState = "closed"
    THEN handles = {}
    ELSE handles = {child \in Children : childState[child] # "absent"}
InvPollRequiresHandle ==
    \A child \in Children : observed[child] # "none" => child \in handles
InvObservedReceiptIsCurrent ==
    \A child \in Children : observed[child] \in TerminalChildStates =>
        observed[child] = childState[child]
InvClosedHasNoRunningChildren ==
    parentState = "closed" =>
        \A child \in Children : childState[child] # "running"
InvClosedHasNoHandles ==
    parentState = "closed" => handles = {}
InvTerminalResourcesSealed ==
    \A child \in Children : childState[child] \in TerminalChildStates =>
        journalSealed[child]
InvClosedResourcesSealed ==
    parentState = "closed" => \A child \in Children : journalSealed[child]
InvPendingSealedWriteIsUnknown ==
    \A child \in Children :
        (child \in activeJournalWrites /\ journalSealed[child]) =>
            child \in sideEffectUnknown
InvUnknownSideEffectKeepsQuotaReserved ==
    \A child \in Children :
        child \in sideEffectUnknown => quotaReserved[child]
InvKnownTerminalQuotaReleased ==
    \A child \in Children :
        childState[child] \in {"completed", "failed", "cancelled"} =>
            ~quotaReserved[child]
\* Abandonment is only reachable after the parent tried a forced abort, so the
\* parent can never drop a child it has not first tried to stop harder. Scoped to
\* the closing phase: FinishClose resets the run-scoped abort bookkeeping, so the
\* implication is about the escalation decision, not the post-close ledger.
InvAbandonImpliesForced ==
    parentState = "closing" =>
        \A child \in Children : childState[child] = "abandoned" =>
            child \in forceRequested

Termination == (parentState = "closing") ~> (parentState = "closed")
====
