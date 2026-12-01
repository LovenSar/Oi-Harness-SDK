---- MODULE ToolFailureTermination ----
(*
 * Bounded failure guard for one registered tool and rotating unknown names.
 *
 * Implementation mapping:
 *   - IssueCall abstracts a model response that issues one or two calls.
 *     modelRequests counts model requests; lastCallId increases by batch width,
 *     so each call id is fresh and is excluded from failure identity.
 *   - UnknownToolRejected abstracts ToolExecutionMixin._preflight's missing
 *     spec result (status=rejected, error starts "Error: unknown tool "). All
 *     unknown names map to UnknownBucket while currentToolName retains the
 *     original name for error reporting.
 *   - PolicyDenied abstracts ToolExecutionMixin._authorize_preflight
 *     (status=rejected); registered tools retain their own failure bucket.
 *   - KnownFailure abstracts a deterministic refusal (status=rejected) with an
 *     error and side_effect_unknown=FALSE. failedKeys represents
 *     RunLoopMixin._failing_calls keyed by failure-name bucket and
 *     _call_arguments_key(arguments).
 *   - An exact bucket/argument repeat stops under a new call id. New argument
 *     keys are allowed until MaxDistinctArguments refusals accumulate in the
 *     bucket; the cap then selects RUNTIME_ERROR. Ordinary execution failures
 *     (status=failed) are outside this cap: the implementation caches only an
 *     exact repeated failure, because changed arguments may fix it.
 *   - UnknownSideEffect abstracts _repeated_failing_call's skip for
 *     side_effect_unknown=TRUE. MixedRepeatedFailureAndUnknown abstracts a
 *     batch with both facts; TOOLS_COMPLETED must choose NEEDS_RECONCILIATION.
 *
 * Bounds and abstraction:
 *   - The model has one registered tool, three rotating unknown names, and
 *     three argument values. The registered-tool bucket and shared unknown-name
 *     bucket each admit three distinct failures, so MaxModelRequests=6 covers
 *     the longest path. Call-name rotation is explored nondeterministically.
 *   - Each response has one call or a same-key duplicate pair. Real executor
 *     concurrency, tool effects, persistence, cancellation, deadlines,
 *     approvals, and arbitrary argument values are outside this model. Python
 *     tests cover executor concurrency and successful legal calls.
 *)
EXTENDS Naturals, FiniteSets, TLC

CONSTANT MaxModelRequests, MaxDistinctArguments

ToolName == "probe"
UnknownBucket == "unknown_tool"
UnknownToolNames == {"missing-a", "missing-b", "missing-c"}
ToolNames == UnknownToolNames \cup {ToolName}
ArgumentKeys == {"args-a", "args-b", "args-c"}
FailureBuckets == {UnknownBucket, ToolName}
Statuses == {"running", "runtime_error", "needs_reconciliation"}
TerminalStatuses == {"runtime_error", "needs_reconciliation"}

VARIABLES
    status,
    modelRequests,
    lastCallId,
    batchWidth,
    currentToolName,
    currentKey,
    inFlight,
    failedKeys,
    sideEffectUnknown,
    guardFailure,
    lastEvent,
    lastFailureName

vars == <<status, modelRequests, lastCallId, batchWidth, currentToolName,
          currentKey, inFlight, failedKeys, sideEffectUnknown, guardFailure,
          lastEvent, lastFailureName>>

FailureBucket(kind) ==
    IF kind = "unknown_tool_rejected" THEN UnknownBucket ELSE currentToolName
FailureKey(kind) == <<FailureBucket(kind), currentKey>>
FailureCount(keys, bucket) ==
    Cardinality({key \in keys : key[1] = bucket})
SameKeyRepeat(kind) == (FailureKey(kind) \in failedKeys) \/ (batchWidth = 2)
DistinctArgumentLimit(kind) ==
    FailureCount(failedKeys \cup {FailureKey(kind)}, FailureBucket(kind))
        >= MaxDistinctArguments
GuardShouldStop(kind) ==
    SameKeyRepeat(kind) \/ DistinctArgumentLimit(kind)

Init ==
    /\ status = "running"
    /\ modelRequests = 0
    /\ lastCallId = 0
    /\ batchWidth = 0
    /\ currentToolName = ToolName
    /\ currentKey = "args-a"
    /\ inFlight = FALSE
    /\ failedKeys = {}
    /\ sideEffectUnknown = FALSE
    /\ guardFailure = FALSE
    /\ lastEvent = "init"
    /\ lastFailureName = ""

(* Issue one call or a same-key duplicate pair, rotating names and arguments. *)
IssueCall ==
    /\ status = "running"
    /\ ~inFlight
    /\ modelRequests < MaxModelRequests
    /\ batchWidth' \in {1, 2}
    /\ currentToolName' \in ToolNames
    /\ currentKey' \in ArgumentKeys
    /\ modelRequests' = modelRequests + 1
    /\ lastCallId' = lastCallId + batchWidth'
    /\ inFlight' = TRUE
    /\ lastEvent' = "model_request_started"
    /\ UNCHANGED <<status, failedKeys, sideEffectUnknown, guardFailure,
                    lastFailureName>>

(* A known rejection either records a new bucket/key or closes the run. *)
KnownFailure(kind) ==
    /\ status = "running"
    /\ inFlight
    /\ kind \in {"unknown_tool_rejected", "policy_denied"}
    /\ guardFailure' = GuardShouldStop(kind)
    /\ status' = IF GuardShouldStop(kind) THEN "runtime_error" ELSE "running"
    /\ failedKeys' = failedKeys \cup {FailureKey(kind)}
    /\ sideEffectUnknown' = FALSE
    /\ inFlight' = FALSE
    /\ lastFailureName' = currentToolName
    /\ lastEvent' =
        IF kind = "unknown_tool_rejected"
           /\ FailureKey(kind) \in failedKeys
           /\ lastFailureName # currentToolName
        THEN "unknown_name_rotated"
        ELSE IF SameKeyRepeat(kind)
             THEN "same_arguments_repeated"
             ELSE IF DistinctArgumentLimit(kind)
                  THEN "distinct_argument_limit"
                  ELSE kind
    /\ UNCHANGED <<modelRequests, lastCallId, batchWidth,
                    currentToolName, currentKey>>

UnknownToolRejected ==
    /\ currentToolName \in UnknownToolNames
    /\ KnownFailure("unknown_tool_rejected")

PolicyDenied ==
    /\ currentToolName = ToolName
    /\ KnownFailure("policy_denied")

(* Unknown outcomes are excluded from the failure cache and require reconciliation. *)
UnknownSideEffect ==
    /\ status = "running"
    /\ inFlight
    /\ batchWidth = 1
    /\ status' = "needs_reconciliation"
    /\ inFlight' = FALSE
    /\ sideEffectUnknown' = TRUE
    /\ guardFailure' = FALSE
    /\ lastEvent' = "unknown_side_effect"
    /\ lastFailureName' = currentToolName
    /\ UNCHANGED <<modelRequests, lastCallId, batchWidth, currentToolName,
                    currentKey, failedKeys>>

(* An unknown side-effect sibling accompanies a repeated unknown-name call. *)
MixedRepeatedFailureAndUnknown ==
    /\ status = "running"
    /\ inFlight
    /\ currentToolName \in UnknownToolNames
    /\ batchWidth = 2
    /\ FailureKey("unknown_tool_rejected") \in failedKeys
    /\ status' = "needs_reconciliation"
    /\ inFlight' = FALSE
    /\ sideEffectUnknown' = TRUE
    /\ guardFailure' = TRUE
    /\ lastEvent' = "repeated_failure_and_unknown_side_effect"
    /\ lastFailureName' = currentToolName
    /\ UNCHANGED <<modelRequests, lastCallId, batchWidth, currentToolName,
                    currentKey, failedKeys>>

ResolveCall ==
    \/ UnknownToolRejected
    \/ PolicyDenied
    \/ UnknownSideEffect
    \/ MixedRepeatedFailureAndUnknown

Next == IssueCall \/ ResolveCall

FairSpec ==
    Init
    /\ [][Next]_vars
    /\ WF_vars(IssueCall)
    /\ WF_vars(ResolveCall)

InvStatusAllowed == status \in Statuses
InvRequestBound == modelRequests <= MaxModelRequests
InvCallIdsIncrease == modelRequests <= lastCallId
InvBatchWidthBound == lastCallId <= 2 * modelRequests
InvCurrentToolNameKnown == currentToolName \in ToolNames
InvCurrentArgumentKnown == currentKey \in ArgumentKeys
InvFailedKeysKnown ==
    \A key \in failedKeys :
        /\ key[1] \in FailureBuckets
        /\ key[2] \in ArgumentKeys
InvDistinctFailureBound ==
    /\ FailureCount(failedKeys, UnknownBucket) <= MaxDistinctArguments
    /\ FailureCount(failedKeys, ToolName) <= MaxDistinctArguments
InvFirstKnownFailureReturnsToModel ==
    lastEvent \in {"unknown_tool_rejected", "policy_denied"}
        => status = "running" /\ ~guardFailure
InvUnknownNameRotationTerminates ==
    lastEvent = "unknown_name_rotated" => status = "runtime_error"
InvGuardFailureWithoutUnknownIsRuntimeError ==
    guardFailure /\ ~sideEffectUnknown => status = "runtime_error"
InvGuardFailureIsTerminal == guardFailure => status \in TerminalStatuses
InvGuardFailureKeepsOriginalName ==
    guardFailure => lastFailureName = currentToolName
InvLastFailureNameKnown == lastFailureName = "" \/ lastFailureName \in ToolNames
InvUnknownOutcomeNeedsReconciliation ==
    sideEffectUnknown => status = "needs_reconciliation"

EventualTerminal == <> (status \in TerminalStatuses)

====
