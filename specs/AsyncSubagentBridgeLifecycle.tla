---- MODULE AsyncSubagentBridgeLifecycle ----
(*
 * Run-scoped, model-facing handle lifecycle for asynchronous chat subagents.
 *
 * Implementation mapping:
 *   - SubagentBridge.start / WebSubagentBridge.start call dispatch_async and
 *     retain the future by child_id.
 *   - subagent_result polls done() and returns either running or the receipt.
 *   - subagent_cancel signals one child.
 *   - finish_run cancels unfinished children, joins every future, then clears
 *     the run-scoped handle table before the next parent run can bind a budget.
 *   - local Chat.cancel / web stop_run and child start share the parent lock, so
 *     start admission linearizes before cancellation or is rejected afterward.
 *
 * The model abstracts child execution as a finite transition. It assumes a
 * child eventually returns or observes cancellation. It does not model provider
 * timeouts, tool side effects, budgets, process crashes, persistence, or UI
 * delivery; SubtaskLifecycle covers the underlying child receipt lifecycle.
 *)
EXTENDS FiniteSets, TLC

CONSTANT Children

ParentStates == {"active", "closing", "closed"}
ChildStates == {"absent", "running", "completed", "failed", "cancelled"}
TerminalChildStates == {"completed", "failed", "cancelled"}
ObservedStates == {"none"} \cup ChildStates

VARIABLES parentState, childState, handles, cancelRequested, observed
vars == <<parentState, childState, handles, cancelRequested, observed>>

Init ==
    /\ parentState = "active"
    /\ childState = [child \in Children |-> "absent"]
    /\ handles = {}
    /\ cancelRequested = {}
    /\ observed = [child \in Children |-> "none"]

Start(child) ==
    /\ parentState = "active"
    /\ child \in Children
    /\ childState[child] = "absent"
    /\ childState' = [childState EXCEPT ![child] = "running"]
    /\ handles' = handles \cup {child}
    /\ UNCHANGED <<parentState, cancelRequested, observed>>

Complete(child) ==
    /\ childState[child] = "running"
    /\ childState' = [childState EXCEPT ![child] = "completed"]
    /\ UNCHANGED <<parentState, handles, cancelRequested, observed>>

Fail(child) ==
    /\ childState[child] = "running"
    /\ childState' = [childState EXCEPT ![child] = "failed"]
    /\ UNCHANGED <<parentState, handles, cancelRequested, observed>>

ResolveCancel(child) ==
    /\ childState[child] = "running"
    /\ child \in cancelRequested
    /\ childState' = [childState EXCEPT ![child] = "cancelled"]
    /\ UNCHANGED <<parentState, handles, cancelRequested, observed>>

CancelChild(child) ==
    /\ parentState # "closed"
    /\ child \in handles
    /\ childState[child] = "running"
    /\ child \notin cancelRequested
    /\ cancelRequested' = cancelRequested \cup {child}
    /\ UNCHANGED <<parentState, childState, handles, observed>>

BeginClose ==
    /\ parentState = "active"
    /\ parentState' = "closing"
    /\ cancelRequested' = cancelRequested \cup
         {child \in Children : childState[child] = "running"}
    /\ UNCHANGED <<childState, handles, observed>>

Poll(child) ==
    /\ child \in handles
    /\ observed' = [observed EXCEPT ![child] = childState[child]]
    /\ UNCHANGED <<parentState, childState, handles, cancelRequested>>

FinishClose ==
    /\ parentState = "closing"
    /\ \A child \in Children : childState[child] # "running"
    /\ parentState' = "closed"
    /\ handles' = {}
    /\ cancelRequested' = {}
    /\ observed' = [child \in Children |-> "none"]
    /\ UNCHANGED childState

ResolveChild(child) == Complete(child) \/ Fail(child) \/ ResolveCancel(child)

Next ==
    \/ \E child \in Children : Start(child)
    \/ \E child \in Children : ResolveChild(child)
    \/ \E child \in Children : CancelChild(child)
    \/ BeginClose
    \/ \E child \in Children : Poll(child)
    \/ FinishClose

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ \A child \in Children : WF_vars(ResolveChild(child))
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

Termination == (parentState = "closing") ~> (parentState = "closed")
====
