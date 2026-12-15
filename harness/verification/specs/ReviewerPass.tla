---------------- MODULE ReviewerPass ----------------
\* D2 periodic reviewer: a model opinion may age a conclusion, but it can
\* never create, revoke, or outrank a platform verdict.
\*
\* Maps to harness/src/adapters/ctf/ctf_router:
\*   board.mark_fact_reverify  -> ReviewerReverify
\*   board.add_fact(flag)      -> PlatformSolve
\*   board._bump_epoch         -> BumpEpoch
\*   board.add_fact(re-observed)-> Reobserve
EXTENDS Naturals, FiniteSets

CONSTANTS FactIds, ChallengeIds, ConclusionKinds, MaxEpoch

VARIABLES facts, solved, ever_solved, epoch

vars == <<facts, solved, ever_solved, epoch>>

Init ==
    /\ facts = [f \in FactIds |->
                  [kind |-> "none", status |-> "none"]]
    /\ solved = [c \in ChallengeIds |-> FALSE]
    /\ ever_solved = {}
    /\ epoch = 0

\* The reviewer may age a conclusion. It has no way to touch a receipt.
ReviewerReverify(f) ==
    /\ facts[f].kind \in ConclusionKinds
    /\ facts[f].status # "reverify"
    /\ facts' = [facts EXCEPT ![f].status = "reverify"]
    /\ UNCHANGED <<solved, ever_solved, epoch>>

\* The platform is the only source of "solved" and of a flag receipt.
PlatformSolve(c, f) ==
    /\ solved[c] = FALSE
    /\ facts[f].kind = "none"
    /\ solved' = [solved EXCEPT ![c] = TRUE]
    /\ facts' = [facts EXCEPT ![f].kind = "flag_correct",
                                  ![f].status = "active"]
    /\ ever_solved' = ever_solved \union {c}
    /\ UNCHANGED epoch

\* An epoch bump ages conclusions; it never touches a receipt.
BumpEpoch ==
    /\ epoch < MaxEpoch
    /\ epoch' = epoch + 1
    /\ facts' = [f \in FactIds |->
                   IF facts[f].kind \in ConclusionKinds
                   THEN [kind |-> facts[f].kind, status |-> "reverify"]
                   ELSE facts[f]]
    /\ UNCHANGED <<solved, ever_solved>>

\* A reverified conclusion observed again becomes current.
Reobserve(f) ==
    /\ facts[f].kind \in ConclusionKinds
    /\ facts[f].status = "reverify"
    /\ facts' = [facts EXCEPT ![f].status = "active"]
    /\ UNCHANGED <<solved, ever_solved, epoch>>

Next ==
    \/ \E f \in FactIds : ReviewerReverify(f)
    \/ \E c \in ChallengeIds : \E f \in FactIds : PlatformSolve(c, f)
    \/ BumpEpoch
    \/ \E f \in FactIds : Reobserve(f)

Spec == Init /\ [][Next]_vars

\* A platform receipt stays active through any reviewer or epoch action.
InvFlagsStayActive ==
    \A f \in FactIds :
        facts[f].kind = "flag_correct" => facts[f].status = "active"

\* Only a conclusion can ever carry the aged status.
InvReverifyIsConclusion ==
    \A f \in FactIds :
        facts[f].status = "reverify" => facts[f].kind \in ConclusionKinds

\* Once the platform says solved, nothing in this model can unsolve it.
InvSolvedStaysSolved ==
    \A c \in ChallengeIds : c \in ever_solved => solved[c]

\* "solved" never appears without a platform event behind it.
InvSolvedComesFromPlatform ==
    \A c \in ChallengeIds : solved[c] => c \in ever_solved

\* The epoch never moves backwards, including on stuttering steps.
PropEpochNeverDecreases == [][epoch' >= epoch]_vars

====
