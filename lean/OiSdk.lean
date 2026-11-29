/-
# OiSdk

Lean 4 models for Oi SDK contracts.

* `OiSdk.Subtask` models the subtask receipt contract (`oi_core/tasks/protocol.py`,
  `oi_core/contracts.py`): run-status to outcome mapping, usage counters and the
  idempotent receipt ledger.
-/
import OiSdk.Subtask
