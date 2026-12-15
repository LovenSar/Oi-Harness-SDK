---------------- MODULE EpochLifecycle ----------------
\* D1 memory invalidation: an environment epoch ages out conclusions while a
\* platform flag receipt keeps its authority, and attempts from an older epoch
\* stop appearing in the replacement worker's avoid set.
\*
\* Maps to harness/src/adapters/ctf/ctf_router:
\*   board._bump_epoch          -> BumpEpoch
\*   board.add_fact             -> AddFact / Reobserve
\*   board.create_intent        -> AddIntent
\*   board.touch_intent         -> ReleaseIntent
\*   handoff.build_dossier      -> BuildDossier (the avoid set)
EXTENDS Naturals, FiniteSets

CONSTANTS FactIds, IntentIds, ConclusionKinds, MaxEpoch

SigOf(i) ==
    CASE i = "i1" -> "sig-1"
      [] i = "i2" -> "sig-2"
      [] OTHER -> "none"

TechOf(i) ==
    CASE i = "i1" -> "sqli"
      [] i = "i2" -> "lfi"
      [] OTHER -> "none"

VARIABLES epoch, facts, intents, forbidden, built_epoch

vars == <<epoch, facts, intents, forbidden, built_epoch>>

Init ==
    /\ epoch = 0
    /\ facts = [f \in FactIds |->
                  [kind |-> "none", status |-> "none", at |-> 0]]
    /\ intents = [i \in IntentIds |->
                    [signature |-> "none", technique |-> "none",
                     at |-> 0, status |-> "none"]]
    /\ forbidden = {}
    /\ built_epoch = 0

\* A worker writes one observation in the current epoch. The evidence check is
\* modelled by the caller: only evidence-bearing conclusions reach AddFact.
AddFact(f, k) ==
    /\ f \in FactIds
    /\ facts[f].kind = "none"
    /\ facts' = [facts EXCEPT ![f].kind = k,
                              ![f].status = "active",
                              ![f].at = epoch]
    /\ UNCHANGED <<epoch, intents, forbidden, built_epoch>>

AddIntent(i) ==
    /\ i \in IntentIds
    /\ intents[i].signature = "none"
    /\ intents' = [intents EXCEPT ![i].signature = SigOf(i),
                                    ![i].technique = TechOf(i),
                                    ![i].at = epoch,
                                    ![i].status = "active"]
    /\ UNCHANGED <<epoch, facts, forbidden, built_epoch>>

ReleaseIntent(i) ==
    /\ intents[i].status = "active"
    /\ intents' = [intents EXCEPT ![i].status = "released"]
    /\ UNCHANGED <<epoch, facts, forbidden, built_epoch>>

\* Attempts whose signature was issued in the live epoch.
LiveIntents ==
    { j \in IntentIds : intents[j].at = epoch /\ intents[j].signature # "none" }

\* Released attempts from the live epoch contribute their technique too.
LiveReleased ==
    { j \in IntentIds : intents[j].at = epoch
                        /\ intents[j].status # "active"
                        /\ intents[j].technique # "none" }

\* The dossier's avoid set: signatures of every attempt made in the live epoch,
\* plus the technique of a non-active attempt from the live epoch. Attempts from
\* an older epoch are deliberately excluded.
BuildDossier ==
    /\ forbidden' =
         { intents[i].signature : i \in LiveIntents }
         \union
         { intents[i].technique : i \in LiveReleased }
    /\ built_epoch' = epoch
    /\ UNCHANGED <<epoch, facts, intents>>

\* A reset or a new platform instance advances the epoch. Conclusions keep their
\* statement but lose their standing; a flag receipt is untouched. The stale
\* avoid cache is not a stored field: the next dossier recomputes it, and
\* built_epoch records which epoch the cached value belongs to.
BumpEpoch ==
    /\ epoch < MaxEpoch
    /\ epoch' = epoch + 1
    /\ facts' = [f \in FactIds |->
                   IF facts[f].kind \in ConclusionKinds
                   THEN [kind |-> facts[f].kind,
                         status |-> "reverify",
                         at |-> facts[f].at]
                   ELSE facts[f]]
    /\ intents' = intents
    /\ UNCHANGED <<intents, forbidden, built_epoch>>

\* A reverified conclusion observed again in the live epoch becomes current.
Reobserve(f) ==
    /\ facts[f].status = "reverify"
    /\ facts' = [facts EXCEPT ![f].status = "active",
                              ![f].at = epoch]
    /\ UNCHANGED <<epoch, intents, forbidden, built_epoch>>

Next ==
    \/ \E f \in FactIds :
         \E k \in ConclusionKinds \union {"flag_correct"} : AddFact(f, k)
    \/ \E i \in IntentIds : AddIntent(i)
    \/ \E i \in IntentIds : ReleaseIntent(i)
    \/ BuildDossier
    \/ BumpEpoch
    \/ \E f \in FactIds : Reobserve(f)

Spec == Init /\ [][Next]_vars

\* Every write lands in one of the declared lifecycle statuses.
InvFactStatusDomain ==
    \A f \in FactIds :
        facts[f].kind = "none"
        \/ facts[f].status \in {"active", "stale", "reverify"}

\* I2 core: an active conclusion always belongs to the live epoch.
InvNoActiveConclusionBelowEpoch ==
    \A f \in FactIds :
        facts[f].kind \in ConclusionKinds /\ facts[f].status = "active"
        => facts[f].at = epoch

\* A platform receipt is never aged out by an epoch bump.
InvFlagReceiptAlwaysActive ==
    \A f \in FactIds :
        facts[f].kind = "flag_correct" => facts[f].status = "active"

\* I2 hard-block channel: a signature tried in an older epoch must not appear
\* in the avoid set a replacement worker receives. The cached avoid set is
\* authoritative only for the epoch it was built in (built_epoch).
InvNoStaleSignatureForbidden ==
    built_epoch = epoch =>
        \A i \in IntentIds :
            intents[i].signature # "none" /\ intents[i].at < epoch
            => intents[i].signature \notin forbidden

InvNoStaleTechniqueForbidden ==
    built_epoch = epoch =>
        \A i \in IntentIds :
            intents[i].technique # "none" /\ intents[i].at < epoch
            => intents[i].technique \notin forbidden

\* A dossier can only forbid routes that were actually tried in this epoch.
InvForbiddenIsCurrent ==
    built_epoch = epoch =>
        \A s \in forbidden :
            \E i \in IntentIds :
                intents[i].at = epoch
                /\ (intents[i].signature = s \/ intents[i].technique = s)
====
