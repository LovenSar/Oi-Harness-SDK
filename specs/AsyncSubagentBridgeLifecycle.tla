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
 * ``childState`` is the PARENT-OBSERVABLE state of a child, not whether an
 * operating-system thread still exists. ``"abandoned"`` means "the parent gave
 * up on this child and sealed it off from parent resources": the thread may
 * still be spinning inside a provider read, but it can no longer spend the
 * parent ledger, append to the parent journal or change parent session state.
 * That is what the implementation guarantees (SealedJournal,
 * RequestAttemptBudget.revoke), and it is what lets ``finish_run`` return
 * without the child cooperating.
 *
 * Escalation is therefore a PARENT action. The earlier version of this module
 * assumed ``WF_vars(ResolveChild(child))``, i.e. that a child eventually
 * completes, fails or observes cancellation. That assumption is precisely what
 * a non-cooperative child violates, so it excluded the ASYNC-CLOSE-001
 * execution from the model and left termination unproven for it. The fairness
 * assumptions now sit on the parent's own escalation steps, so ``Termination``
 * holds for an arbitrarily uncooperative child.
 *
 * Still abstracted away: provider timeouts, tool side effects, token
 * accounting, process crashes, persistence and UI delivery. SubtaskLifecycle
 * covers the underlying child receipt lifecycle.
 *)
EXTENDS FiniteSets, TLC

CONSTANT Children

ParentStates == {"active", "closing", "closed"}
ChildStates == {"absent", "running", "completed", "failed", "cancelled", "abandoned"}
TerminalChildStates == {"completed", "failed", "cancelled", "abandoned"}
ObservedStates == {"none"} \cup ChildStates

VARIABLES parentState, childState, handles, cancelRequested, forceRequested, observed
vars == <<parentState, childState, handles, cancelRequested, forceRequested, observed>>

Init ==
    /\ parentState = "active"
    /\ childState = [child \in Children |-> "absent"]
    /\ handles = {}
    /\ cancelRequested = {}
    /\ forceRequested = {}
    /\ observed = [child \in Children |-> "none"]

Start(child) ==
    /\ parentState = "active"
    /\ child \in Children
    /\ childState[child] = "absent"
    /\ childState' = [childState EXCEPT ![child] = "running"]
    /\ handles' = handles \cup {child}
    /\ UNCHANGED <<parentState, cancelRequested, forceRequested, observed>>

Complete(child) ==
    /\ childState[child] = "running"
    /\ childState' = [childState EXCEPT ![child] = "completed"]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested, observed>>

Fail(child) ==
    /\ childState[child] = "running"
    /\ childState' = [childState EXCEPT ![child] = "failed"]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested, observed>>

ResolveCancel(child) ==
    /\ childState[child] = "running"
    /\ child \in cancelRequested
    /\ childState' = [childState EXCEPT ![child] = "cancelled"]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested, observed>>

CancelChild(child) ==
    /\ parentState # "closed"
    /\ child \in handles
    /\ childState[child] = "running"
    /\ child \notin cancelRequested
    /\ cancelRequested' = cancelRequested \cup {child}
    /\ UNCHANGED <<parentState, childState, handles, forceRequested, observed>>

BeginClose ==
    /\ parentState = "active"
    /\ parentState' = "closing"
    /\ cancelRequested' = cancelRequested \cup
         {child \in Children : childState[child] = "running"}
    /\ UNCHANGED <<childState, handles, forceRequested, observed>>

\* Rung 2: the cooperative grace expired, so the parent force-aborts the
\* child's in-flight provider read instead of only asking it to stop.
Escalate(child) ==
    /\ parentState = "closing"
    /\ childState[child] = "running"
    /\ child \in cancelRequested
    /\ child \notin forceRequested
    /\ forceRequested' = forceRequested \cup {child}
    /\ UNCHANGED <<parentState, childState, handles, cancelRequested, observed>>

\* Rung 3: the forced grace also expired, so the parent stops waiting. The child
\* becomes "abandoned": sealed off from parent resources and no longer counted
\* as a live child of this run.
Abandon(child) ==
    /\ parentState = "closing"
    /\ childState[child] = "running"
    /\ child \in forceRequested
    /\ childState' = [childState EXCEPT ![child] = "abandoned"]
    /\ UNCHANGED <<parentState, handles, cancelRequested, forceRequested, observed>>

Poll(child) ==
    /\ child \in handles
    /\ observed' = [observed EXCEPT ![child] = childState[child]]
    /\ UNCHANGED <<parentState, childState, handles, cancelRequested, forceRequested>>

FinishClose ==
    /\ parentState = "closing"
    /\ \A child \in Children : childState[child] # "running"
    /\ parentState' = "closed"
    /\ handles' = {}
    /\ cancelRequested' = {}
    /\ forceRequested' = {}
    /\ observed' = [child \in Children |-> "none"]
    /\ UNCHANGED childState

ResolveChild(child) == Complete(child) \/ Fail(child) \/ ResolveCancel(child)

Next ==
    \/ \E child \in Children : Start(child)
    \/ \E child \in Children : ResolveChild(child)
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
