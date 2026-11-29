/-!
# OiSdk.Subtask

Lean 4 model of the SDK subtask receipt contract.  The model is a total, pure
projection of the Python contract.  It covers the parts of the contract that are
decidable without a Python runtime: the run-status to outcome mapping, the
optional usage counters, and the first-write-wins receipt ledger.

## Correspondence to Python

* `RunStatus` mirrors `oi_core/contracts.py` (`class RunStatus(str, Enum)`, 15
  constructors).
* `outcomeFor` mirrors `_RUN_STATUS_OUTCOMES` in `oi_core/tasks/protocol.py`
  together with `outcome_for_run_status`.  Python falls back to `"failed"` for
  unknown status strings.  The fallback has no Lean counterpart because
  `RunStatus` is closed.  Adding a status to the Python enum forces a new case
  in `outcomeFor` at compile time, so a new status cannot be mapped by accident.
* `Canonical` / `canonicalOutcomes` mirror `CANONICAL_OUTCOMES` (7 values).
* `Usage` mirrors `SubtaskUsage` in `oi_core/tasks/protocol.py` (six optional
  `Nat` counters).  Python stores `usage_complete` as a boolean and does not
  cross-check it against the counters.  Here `usageComplete` is computed from the
  counters, which states the intended invariant; theorem 4 proves it equals
  "every counter is present".
* `Ledger` / `record` model the post-state of `SubtaskLimitKernel._record`
  (`oi_core/tasks/kernel.py`).  Python raises on a duplicate write for the same
  child.  A raised error does not change the stored records, so the ledger
  post-state is first-write-wins, which is what `record` computes and what
  theorem 2 proves.

## Theorem index

1. `outcomeFor_canonical`, `outcomeFor_mem_canonical`: the image of
   `outcomeFor` lies in the seven canonical outcomes.
2. `record_idempotent`: recording the same run id again leaves the ledger
   unchanged, even when the second report carries a different usage value.
3. `record_preserves_entries`, `record_lookup_preserves_other`,
   `usage_counters_nonneg`, `ledger_usage_nonneg`,
   `record_ledger_usage_nonneg`: recording a receipt changes no existing entry,
   every counter is a natural number, and every ledger entry stays non-negative
   after a record.
4. `usageComplete_eq_true_iff`: `usageComplete` holds exactly when all six
   counters are `some`.

Extras: `outcomeFor_range` characterizes the exact image of the mapping,
`outcomeFor_ne_killed` records that `killed` is canonical but unreachable from
`RunStatus`, `lookup_record_self_of_fresh` gives the value written for a fresh
id, and `contains_iff_lookup_isSome` bridges the ledger scan with the lookup.
-/

namespace OiSdk.Subtask

/-! ## Run status and canonical outcome -/

/-- Kernel run status.  One constructor per value of `oi_core.contracts.RunStatus`. -/
inductive RunStatus where
  | completed
  | maxTurns
  | budgetExceeded
  | cancelled
  | deadlineExceeded
  | modelError
  | protocolError
  | persistenceError
  | needsReconciliation
  | waitingApproval
  | runtimeError
  | incomplete
  | blocked
  | empty
  | stopHookPrevented
  deriving DecidableEq, Repr

/-- Canonical subtask outcomes, one constructor per member of
`CANONICAL_OUTCOMES` in `oi_core/tasks/protocol.py`. -/
inductive Outcome where
  | completed
  | failed
  | timedOut
  | cancelled
  | killed
  | blocked
  | needsReconciliation
  deriving DecidableEq, Repr

/-- The seven canonical outcomes as a list. -/
def canonicalOutcomes : List Outcome :=
  [.completed, .failed, .timedOut, .cancelled, .killed, .blocked,
   .needsReconciliation]

/-- Membership in the canonical outcome set. -/
inductive Canonical : Outcome → Prop where
  | completed : Canonical .completed
  | failed : Canonical .failed
  | timedOut : Canonical .timedOut
  | cancelled : Canonical .cancelled
  | killed : Canonical .killed
  | blocked : Canonical .blocked
  | needsReconciliation : Canonical .needsReconciliation

/-- Run-status to outcome mapping.  Matches `_RUN_STATUS_OUTCOMES` row by row.
The five error statuses, `incomplete`, `empty` and `stopHookPrevented` share the
`failed` fallback row of the Python table. -/
def outcomeFor : RunStatus → Outcome
  | .completed => .completed
  | .cancelled => .cancelled
  | .deadlineExceeded => .timedOut
  | .needsReconciliation => .needsReconciliation
  | .waitingApproval => .blocked
  | .blocked => .blocked
  | .maxTurns => .failed
  | .budgetExceeded => .failed
  | .modelError => .failed
  | .protocolError => .failed
  | .persistenceError => .failed
  | .runtimeError => .failed
  | .incomplete => .failed
  | .empty => .failed
  | .stopHookPrevented => .failed

/-- Theorem 1, predicate form.  Every status maps to a canonical outcome.
The proof is an exhaustive `cases` over the 15 constructors. -/
theorem outcomeFor_canonical (s : RunStatus) : Canonical (outcomeFor s) := by
  cases s
  · exact .completed
  · exact .failed
  · exact .failed
  · exact .cancelled
  · exact .timedOut
  · exact .failed
  · exact .failed
  · exact .failed
  · exact .needsReconciliation
  · exact .blocked
  · exact .failed
  · exact .failed
  · exact .blocked
  · exact .failed
  · exact .failed

/-- Theorem 1, list form.  The value of `outcomeFor` is a member of the seven
canonical outcomes. -/
theorem outcomeFor_mem_canonical (s : RunStatus) :
    outcomeFor s ∈ canonicalOutcomes := by
  cases s <;> decide

/-- Exact image of the mapping.  Six outcomes are reachable.  `killed` is
canonical but no `RunStatus` produces it. -/
def representedOutcomes : List Outcome :=
  [.completed, .failed, .timedOut, .cancelled, .blocked, .needsReconciliation]

/-- Mapping completeness in both directions: an outcome is produced by some run
status exactly when it is one of the six represented outcomes. -/
theorem outcomeFor_range (o : Outcome) :
    (∃ s : RunStatus, outcomeFor s = o) ↔ o ∈ representedOutcomes := by
  constructor
  · rintro ⟨s, rfl⟩
    cases s <;> decide
  · intro h
    simp [representedOutcomes] at h
    rcases h with rfl | rfl | rfl | rfl | rfl | rfl
    · exact ⟨.completed, rfl⟩
    · exact ⟨.maxTurns, rfl⟩
    · exact ⟨.deadlineExceeded, rfl⟩
    · exact ⟨.cancelled, rfl⟩
    · exact ⟨.waitingApproval, rfl⟩
    · exact ⟨.needsReconciliation, rfl⟩

/-- `killed` is canonical but not in the image of `outcomeFor`.  The kernel
reaches it only through an explicit killed receipt, not through status mapping,
so this theorem fixes the boundary of the mapping. -/
theorem outcomeFor_ne_killed (s : RunStatus) : outcomeFor s ≠ Outcome.killed := by
  cases s <;> decide

/-! ## Usage counters -/

/-- Observed child usage, mirroring `SubtaskUsage`.  Every counter is `Option
Nat`, so a missing counter is `none` and never reads as zero.  Natural numbers
make negative recorded usage unrepresentable. -/
structure Usage where
  attempts : Option Nat := none
  tokens : Option Nat := none
  inputTokens : Option Nat := none
  outputTokens : Option Nat := none
  toolUses : Option Nat := none
  durationMs : Option Nat := none
  deriving DecidableEq, Repr

/-- Computed usage-completeness flag.  True exactly when all six counters were
reported. -/
def usageComplete (u : Usage) : Bool :=
  u.attempts.isSome && u.tokens.isSome && u.inputTokens.isSome &&
    u.outputTokens.isSome && u.toolUses.isSome && u.durationMs.isSome

/-- Theorem 4.  The computed flag holds exactly when all six counters are
`some`. -/
theorem usageComplete_eq_true_iff (u : Usage) :
    usageComplete u = true ↔
      (u.attempts.isSome ∧ u.tokens.isSome ∧ u.inputTokens.isSome ∧
       u.outputTokens.isSome ∧ u.toolUses.isSome ∧ u.durationMs.isSome) := by
  simp [usageComplete, and_assoc]

/-- Every counter of a usage record is non-negative.  `Usage` stores `Nat`, so
this holds by construction; reading a missing counter as `0` is also
non-negative. -/
def UsageNonneg (u : Usage) : Prop :=
  0 ≤ u.attempts.getD 0 ∧ 0 ≤ u.tokens.getD 0 ∧
    0 ≤ u.inputTokens.getD 0 ∧ 0 ≤ u.outputTokens.getD 0 ∧
      0 ≤ u.toolUses.getD 0 ∧ 0 ≤ u.durationMs.getD 0

/-- Theorem 3, non-negativity part. -/
theorem usage_counters_nonneg (u : Usage) : UsageNonneg u := by
  simp [UsageNonneg]

/-! ## Receipt ledger -/

/-- One recorded receipt: a run id and the usage observed for it. -/
structure Entry where
  runId : String
  usage : Usage
  deriving DecidableEq, Repr

/-- Receipt ledger, newest entry first. -/
abbrev Ledger := List Entry

/-- Whether the ledger already holds a receipt for `id`. -/
def contains : Ledger → String → Bool
  | [], _ => false
  | e :: es, id => if e.runId = id then true else contains es id

/-- Usage recorded for `id`, first matching entry wins. -/
def lookup : Ledger → String → Option Usage
  | [], _ => none
  | e :: es, id => if e.runId = id then some e.usage else lookup es id

/-- Record a receipt.  A run id already present keeps its first recorded usage,
so a duplicate report leaves the ledger unchanged. -/
def record (l : Ledger) (id : String) (u : Usage) : Ledger :=
  if contains l id then l else ⟨id, u⟩ :: l

/-- Recording for a present id is a no-op. -/
theorem record_noop_of_contains (l : Ledger) (id : String) (u : Usage)
    (h : contains l id = true) : record l id u = l := by
  simp [record, h]

/-- Recording for an absent id prepends the new entry. -/
theorem record_cons_of_not_contains (l : Ledger) (id : String) (u : Usage)
    (h : contains l id = false) : record l id u = ⟨id, u⟩ :: l := by
  simp [record, h]

/-- Theorem 2.  Recording the same run id twice equals recording it once.  The
second usage value is arbitrary, because the first-write-wins branch ignores it.
This models the post-state of the Python duplicate rejection, whose raised error
leaves the stored records untouched. -/
theorem record_idempotent (l : Ledger) (id : String) (u v : Usage) :
    record (record l id u) id v = record l id u := by
  unfold record
  by_cases h : contains l id = true
  · simp [h]
  · have hf : contains l id = false := by
      cases hb : contains l id <;> simp_all
    simp [hf, contains]

/-- The exact statement from the contract: a repeated identical report changes
nothing.  Immediate from `record_idempotent`. -/
theorem record_idempotent_same (l : Ledger) (id : String) (u : Usage) :
    record (record l id u) id u = record l id u :=
  record_idempotent l id u u

/-- Theorem 3, preservation part.  Recording a receipt never drops or replaces
an existing entry, so existing usage values stay non-negative and unchanged. -/
theorem record_preserves_entries (l : Ledger) (id : String) (u : Usage) :
    ∀ e ∈ l, e ∈ record l id u := by
  intro e he
  unfold record
  by_cases h : contains l id = true
  · simp [h, he]
  · simp [h, he]

/-- Theorem 3, ledger form.  Every usage recorded in a ledger has non-negative
counters. -/
theorem ledger_usage_nonneg (l : Ledger) :
    ∀ e ∈ l, UsageNonneg e.usage := by
  intro e _
  exact usage_counters_nonneg e.usage

/-- Theorem 3, record form.  Recording a receipt cannot introduce a negative
counter: every entry of the resulting ledger is non-negative. -/
theorem record_ledger_usage_nonneg (l : Ledger) (id : String) (u : Usage) :
    ∀ e ∈ record l id u, UsageNonneg e.usage := by
  intro e he
  unfold record at he
  by_cases h : contains l id = true
  · simp [h] at he
    exact ledger_usage_nonneg l e he
  · have hf : contains l id = false := by
      cases hb : contains l id <;> simp_all
    simp [hf] at he
    rcases he with rfl | he
    · exact usage_counters_nonneg u
    · exact ledger_usage_nonneg l e he

/-- Recording a fresh id yields exactly the new usage under that id. -/
theorem lookup_record_self_of_fresh (l : Ledger) (id : String) (u : Usage)
    (h : contains l id = false) : lookup (record l id u) id = some u := by
  simp [record, h, lookup]

/-- Theorem 3, keyed form.  Recording usage under one run id leaves the usage
recorded under every other run id unchanged. -/
theorem record_lookup_preserves_other (l : Ledger) (id other : String)
    (u : Usage) (h : other ≠ id) :
    lookup (record l id u) other = lookup l other := by
  unfold record
  by_cases hc : contains l id = true
  · simp [hc]
  · simp [hc, lookup, h, Ne.symm h]

/-- Bridge between the boolean scan and the lookup: a run id is present exactly
when its lookup succeeds.  This connects `record`'s guard with the observable
usage function. -/
theorem contains_iff_lookup_isSome (l : Ledger) (id : String) :
    contains l id = true ↔ (lookup l id).isSome := by
  induction l with
  | nil => simp [contains, lookup]
  | cons e es ih =>
    by_cases h : e.runId = id
    · simp [contains, lookup, h]
    · simp [contains, lookup, h, ih]

end OiSdk.Subtask
