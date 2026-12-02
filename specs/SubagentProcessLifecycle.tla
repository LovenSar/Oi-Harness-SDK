---- MODULE SubagentProcessLifecycle ----
(***************************************************************************
 * One generic subagent worker starts behind an OS-containment gate.
 * Parent cancellation fences IPC before terminating and reaping the worker
 * tree. A tool RPC already executing in the parent may have an unknown effect.
 * The model covers process containment and parent-visible IPC, not tool
 * implementation internals or equivalence between OS APIs and this model.
 *************************************************************************** *)
EXTENDS Naturals, FiniteSets, TLC

ParentStates == {"running", "closing", "closed", "crashed"}
WorkerStates == {"absent", "starting", "running", "exit_pending",
                 "failed", "terminating", "reaped", "terminated"}

CONSTANTS MaxAttempts, MaxFrames
ASSUME MaxAttempts \in Nat
ASSUME MaxFrames \in Nat

VARIABLES parentState,
          workerState,
          contained,
          startGateReleased,
          factoryStarted,
          workerAlive,
          descendantAlive,
          fenced,
          startFailed,
          toolActive,
          sideEffectUnknown,
          admittedAttempts,
          admittedAtFence,
          sentFrames,
          receivedFrames,
          acceptedFrames,
          acceptedAtFence,
          rejectedFrames

vars == <<parentState,
          workerState,
          contained,
          startGateReleased,
          factoryStarted,
          workerAlive,
          descendantAlive,
          fenced,
          startFailed,
          toolActive,
          sideEffectUnknown,
          admittedAttempts,
          admittedAtFence,
          sentFrames,
          receivedFrames,
          acceptedFrames,
          acceptedAtFence,
          rejectedFrames>>

Init ==
    /\ parentState = "running"
    /\ workerState = "absent"
    /\ contained = FALSE
    /\ startGateReleased = FALSE
    /\ factoryStarted = FALSE
    /\ workerAlive = FALSE
    /\ descendantAlive = FALSE
    /\ fenced = FALSE
    /\ startFailed = FALSE
    /\ toolActive = FALSE
    /\ sideEffectUnknown = FALSE
    /\ admittedAttempts = 0
    /\ admittedAtFence = 0
    /\ sentFrames = 0
    /\ receivedFrames = 0
    /\ acceptedFrames = 0
    /\ acceptedAtFence = 0
    /\ rejectedFrames = 0

LaunchWorker ==
    /\ parentState = "running"
    /\ workerState = "absent"
    /\ workerState' = "starting"
    /\ workerAlive' = TRUE
    /\ UNCHANGED <<parentState, contained, startGateReleased, factoryStarted,
                   descendantAlive, fenced, startFailed, toolActive,
                   sideEffectUnknown, admittedAttempts, admittedAtFence,
                   sentFrames, receivedFrames, acceptedFrames,
                   acceptedAtFence, rejectedFrames>>

AttachContainment ==
    /\ workerState = "starting"
    /\ workerAlive
    /\ ~contained
    /\ contained' = TRUE
    /\ UNCHANGED <<parentState, workerState, startGateReleased, factoryStarted,
                   workerAlive, descendantAlive, fenced, startFailed,
                   toolActive, sideEffectUnknown, admittedAttempts,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

AttachFailure ==
    /\ parentState = "running"
    /\ workerState = "starting"
    /\ workerAlive
    /\ ~contained
    /\ parentState' = "closing"
    /\ workerState' = "terminating"
    /\ fenced' = TRUE
    /\ startFailed' = TRUE
    /\ admittedAtFence' = admittedAttempts
    /\ acceptedAtFence' = acceptedFrames
    /\ sideEffectUnknown' = (sideEffectUnknown \/ toolActive)
    /\ UNCHANGED <<contained, startGateReleased, factoryStarted,
                   workerAlive, descendantAlive, toolActive, admittedAttempts,
                   sentFrames, receivedFrames, acceptedFrames, rejectedFrames>>

ReleaseStartGate ==
    /\ parentState = "running"
    /\ workerState = "starting"
    /\ workerAlive
    /\ contained
    /\ ~startGateReleased
    /\ startGateReleased' = TRUE
    /\ UNCHANGED <<parentState, workerState, contained, factoryStarted,
                   workerAlive, descendantAlive, fenced, startFailed,
                   toolActive, sideEffectUnknown, admittedAttempts,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

StartFactory ==
    /\ parentState = "running"
    /\ workerState = "starting"
    /\ workerAlive
    /\ contained
    /\ startGateReleased
    /\ factoryStarted' = TRUE
    /\ workerState' = "running"
    /\ UNCHANGED <<parentState, contained, startGateReleased, workerAlive,
                   descendantAlive, fenced, startFailed, toolActive,
                   sideEffectUnknown, admittedAttempts, admittedAtFence,
                   sentFrames, receivedFrames, acceptedFrames,
                   acceptedAtFence, rejectedFrames>>

SpawnDescendant ==
    /\ parentState = "running"
    /\ workerState = "running"
    /\ workerAlive
    /\ ~descendantAlive
    /\ descendantAlive' = TRUE
    /\ UNCHANGED <<parentState, workerState, contained, startGateReleased,
                   factoryStarted, workerAlive, fenced, startFailed,
                   toolActive, sideEffectUnknown, admittedAttempts,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

AdmitProviderAttempt ==
    /\ parentState = "running"
    /\ workerState = "running"
    /\ workerAlive
    /\ ~fenced
    /\ admittedAttempts < MaxAttempts
    /\ admittedAttempts' = admittedAttempts + 1
    /\ UNCHANGED <<parentState, workerState, contained, startGateReleased,
                   factoryStarted, workerAlive, descendantAlive, fenced,
                   startFailed, toolActive, sideEffectUnknown,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

BeginToolRpc ==
    /\ parentState = "running"
    /\ workerState = "running"
    /\ workerAlive
    /\ ~fenced
    /\ ~toolActive
    /\ toolActive' = TRUE
    /\ UNCHANGED <<parentState, workerState, contained, startGateReleased,
                   factoryStarted, workerAlive, descendantAlive, fenced,
                   startFailed, sideEffectUnknown, admittedAttempts,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

FinishToolRpc ==
    /\ toolActive
    /\ toolActive' = FALSE
    /\ UNCHANGED <<parentState, workerState, contained, startGateReleased,
                   factoryStarted, workerAlive, descendantAlive, fenced,
                   startFailed, sideEffectUnknown, admittedAttempts,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

SendFrame ==
    /\ factoryStarted
    /\ workerAlive
    /\ sentFrames < MaxFrames
    /\ sentFrames' = sentFrames + 1
    /\ UNCHANGED <<parentState, workerState, contained, startGateReleased,
                   factoryStarted, workerAlive, descendantAlive, fenced,
                   startFailed, toolActive, sideEffectUnknown,
                   admittedAttempts, admittedAtFence, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

ReceiveFrame ==
    /\ receivedFrames < sentFrames
    /\ receivedFrames' = receivedFrames + 1
    /\ IF fenced
          THEN /\ rejectedFrames' = rejectedFrames + 1
               /\ UNCHANGED acceptedFrames
          ELSE /\ acceptedFrames' = acceptedFrames + 1
               /\ UNCHANGED rejectedFrames
    /\ UNCHANGED <<parentState, workerState, contained, startGateReleased,
                   factoryStarted, workerAlive, descendantAlive, fenced,
                   startFailed, toolActive, sideEffectUnknown,
                   admittedAttempts, admittedAtFence, sentFrames,
                   acceptedAtFence>>

WorkerReportsResult ==
    /\ parentState = "running"
    /\ workerState = "running"
    /\ workerAlive
    /\ ~toolActive
    /\ workerState' = "exit_pending"
    /\ UNCHANGED <<parentState, contained, startGateReleased, factoryStarted,
                   workerAlive, descendantAlive, fenced, startFailed, toolActive,
                   sideEffectUnknown, admittedAttempts, admittedAtFence,
                   sentFrames, receivedFrames, acceptedFrames,
                   acceptedAtFence, rejectedFrames>>

ParentReapsResultTree ==
    /\ parentState = "running"
    /\ workerState = "exit_pending"
    /\ workerAlive
    /\ workerState' = "reaped"
    /\ workerAlive' = FALSE
    /\ descendantAlive' = FALSE
    /\ UNCHANGED <<parentState, contained, startGateReleased, factoryStarted,
                   fenced, startFailed, toolActive, sideEffectUnknown,
                   admittedAttempts, admittedAtFence, sentFrames,
                   receivedFrames, acceptedFrames, acceptedAtFence,
                   rejectedFrames>>

WorkerCrashes ==
    /\ workerState \in {"starting", "running"}
    /\ workerAlive
    /\ workerState' = "failed"
    /\ workerAlive' = FALSE
    /\ sideEffectUnknown' = (sideEffectUnknown \/ toolActive)
    /\ UNCHANGED <<parentState, contained, startGateReleased, factoryStarted,
                   descendantAlive, fenced, startFailed, toolActive,
                   admittedAttempts, admittedAtFence, sentFrames,
                   receivedFrames, acceptedFrames, acceptedAtFence,
                   rejectedFrames>>

RequestClose ==
    /\ parentState = "running"
    /\ parentState' = "closing"
    /\ fenced' = TRUE
    /\ admittedAtFence' = admittedAttempts
    /\ acceptedAtFence' = acceptedFrames
    /\ sideEffectUnknown' = (sideEffectUnknown \/ toolActive)
    /\ UNCHANGED <<workerState, contained, startGateReleased, factoryStarted,
                   workerAlive, descendantAlive, startFailed, toolActive,
                   admittedAttempts, sentFrames, receivedFrames,
                   acceptedFrames, rejectedFrames>>

TerminateTree ==
    /\ parentState = "closing"
    /\ workerAlive \/ descendantAlive
    /\ workerAlive' = FALSE
    /\ descendantAlive' = FALSE
    /\ workerState' = "terminating"
    /\ sideEffectUnknown' = (sideEffectUnknown \/ toolActive)
    /\ UNCHANGED <<parentState, contained, startGateReleased, factoryStarted,
                   fenced, startFailed, toolActive, admittedAttempts,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

ReapWorker ==
    /\ workerState \in {"exit_pending", "failed", "terminating"}
    /\ ~workerAlive
    /\ workerState' = "reaped"
    /\ descendantAlive' = FALSE
    /\ UNCHANGED <<parentState, contained, startGateReleased, factoryStarted,
                   workerAlive, fenced, startFailed, toolActive,
                   sideEffectUnknown, admittedAttempts, admittedAtFence,
                   sentFrames, receivedFrames, acceptedFrames,
                   acceptedAtFence, rejectedFrames>>

CloseParent ==
    /\ parentState = "closing"
    /\ workerState \in {"absent", "reaped"}
    /\ ~workerAlive
    /\ ~descendantAlive
    /\ parentState' = "closed"
    /\ UNCHANGED <<workerState, contained, startGateReleased, factoryStarted,
                   workerAlive, descendantAlive, fenced, startFailed,
                   toolActive, sideEffectUnknown, admittedAttempts,
                   admittedAtFence, sentFrames, receivedFrames,
                   acceptedFrames, acceptedAtFence, rejectedFrames>>

ParentCrash ==
    /\ parentState \in {"running", "closing"}
    /\ parentState' = "crashed"
    /\ fenced' = TRUE
    /\ admittedAtFence' = admittedAttempts
    /\ acceptedAtFence' = acceptedFrames
    /\ sideEffectUnknown' = (sideEffectUnknown \/ toolActive)
    /\ UNCHANGED <<workerState, contained, startGateReleased, factoryStarted,
                   workerAlive, descendantAlive, startFailed, toolActive,
                   admittedAttempts, sentFrames, receivedFrames,
                   acceptedFrames, rejectedFrames>>

WatchdogKillsTree ==
    /\ parentState = "crashed"
    /\ workerAlive \/ descendantAlive
    /\ workerAlive' = FALSE
    /\ descendantAlive' = FALSE
    /\ workerState' = "terminated"
    /\ UNCHANGED <<parentState, contained, startGateReleased, factoryStarted,
                   fenced, startFailed, toolActive, sideEffectUnknown,
                   admittedAttempts, admittedAtFence, sentFrames,
                   receivedFrames, acceptedFrames, acceptedAtFence,
                   rejectedFrames>>

Next ==
    \/ LaunchWorker
    \/ AttachContainment
    \/ AttachFailure
    \/ ReleaseStartGate
    \/ StartFactory
    \/ SpawnDescendant
    \/ AdmitProviderAttempt
    \/ BeginToolRpc
    \/ FinishToolRpc
    \/ SendFrame
    \/ ReceiveFrame
    \/ WorkerReportsResult
    \/ ParentReapsResultTree
    \/ WorkerCrashes
    \/ RequestClose
    \/ TerminateTree
    \/ ReapWorker
    \/ CloseParent
    \/ ParentCrash
    \/ WatchdogKillsTree

CloseProgress == TerminateTree \/ ParentReapsResultTree \/ ReapWorker \/ CloseParent

Spec == Init /\ [][Next]_vars
FairSpec == Spec /\ WF_vars(CloseProgress) /\ WF_vars(WatchdogKillsTree)

TypeOK ==
    /\ parentState \in ParentStates
    /\ workerState \in WorkerStates
    /\ contained \in BOOLEAN
    /\ startGateReleased \in BOOLEAN
    /\ factoryStarted \in BOOLEAN
    /\ workerAlive \in BOOLEAN
    /\ descendantAlive \in BOOLEAN
    /\ fenced \in BOOLEAN
    /\ startFailed \in BOOLEAN
    /\ toolActive \in BOOLEAN
    /\ sideEffectUnknown \in BOOLEAN
    /\ admittedAttempts \in 0..MaxAttempts
    /\ admittedAtFence \in 0..MaxAttempts
    /\ sentFrames \in 0..MaxFrames
    /\ receivedFrames \in 0..MaxFrames
    /\ acceptedFrames \in 0..MaxFrames
    /\ acceptedAtFence \in 0..MaxFrames
    /\ rejectedFrames \in 0..MaxFrames

InvGateRequiresContainment == startGateReleased => contained
InvFactoryRequiresContainment == factoryStarted => contained /\ startGateReleased
InvAttachFailureNeverStartsFactory == startFailed => ~startGateReleased /\ ~factoryStarted
InvReapedHasNoProcesses == workerState = "reaped" => ~workerAlive /\ ~descendantAlive
InvTerminatedHasNoProcesses == workerState = "terminated" => ~workerAlive /\ ~descendantAlive
InvResultWaitsForParentReap == workerState = "exit_pending" => workerAlive
InvClosedHasNoProcesses == parentState = "closed" => ~workerAlive /\ ~descendantAlive
InvFenceBlocksNewAttempts == fenced => admittedAttempts <= admittedAtFence
InvFenceRejectsLateFrames == fenced => acceptedFrames <= acceptedAtFence
InvFrameAccounting == acceptedFrames + rejectedFrames = receivedFrames
InvUnknownToolOutcome == fenced /\ toolActive => sideEffectUnknown

PropClosingEventuallyResolves ==
    parentState = "closing" ~>
        (parentState = "closed" \/ parentState = "crashed")

PropParentCrashEventuallyKillsTree ==
    parentState = "crashed" ~> (~workerAlive /\ ~descendantAlive)

PropResultEventuallyReaped ==
    workerState = "exit_pending" ~>
        (workerState = "reaped"
         \/ (parentState = "crashed" /\ ~workerAlive /\ ~descendantAlive))

====
