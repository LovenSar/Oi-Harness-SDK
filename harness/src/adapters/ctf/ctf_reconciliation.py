"""Explicit, non-replaying reconciliation for interrupted CTF tool calls."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from oi_core.state import RuntimeState
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from adapters.ctf.ctf_journal import CTFRunJournal, CTFWorkspaceLease


class CTFReconciliationError(RuntimeError):
    """A CTF recovery report cannot be safely applied to this checkpoint."""


class CTFReconciliationService:
    """Inspect and resolve only explicitly confirmed non-execution reports."""

    def __init__(self, work_dir: str | Path):
        self.work_dir = Path(work_dir).expanduser().resolve()
        self.database_path = self.work_dir / "runtime.sqlite3"
        self.checkpoint_path = self.work_dir / "runtime_state.json"

    def list_pending(self) -> list[dict[str, Any]]:
        lease, store, state = self._open()
        try:
            session_id = state.runtime_journal_session_id
            self._require_ctf_session(store, state)
            operations = store.list_reconciliation_operations(session_id)
            operation_by_id = {(item["run_id"], item["call_id"]): item
                               for item in operations}
            checkpoint_by_id = {}
            for item in state.pending_reconciliation:
                key = (str(item.get("run_id") or ""), str(item.get("call_id") or ""))
                if key in operation_by_id:
                    checkpoint_by_id[key] = self._checkpoint_item(operation_by_id[key])
                elif self._resolved_invocation(store, session_id, *key):
                    continue
                else:
                    raise CTFReconciliationError(
                        "checkpoint contains an unresolved operation missing from SQLite")
            for key, operation in operation_by_id.items():
                checkpoint_by_id.setdefault(key, self._checkpoint_item(operation))
            normalized = list(checkpoint_by_id.values())
            has_reconciled = any(
                item.get("state") == "reconciled_result_committed"
                and isinstance(item.get("result"), dict)
                and (item["result"].get("authoritative_receipt") is True
                     or item["result"].get("human_reported_outcome") == "not_executed")
                for run in store.list_runs(session_id)
                for item in store.list_tool_invocations(run["run_id"])
            )
            repaired_stop_reason = (not normalized and has_reconciled
                                    and state.stop_reason in {"", "needs_reconciliation"})
            if (normalized != state.pending_reconciliation
                    or (normalized and state.stop_reason != "needs_reconciliation")
                    or (not normalized and state.stop_reason == "needs_reconciliation")
                    or repaired_stop_reason):
                state.pending_reconciliation = normalized
                state.stop_reason = ("needs_reconciliation" if normalized
                                     else "manual_reconciliation_recorded")
                state.write(self.checkpoint_path)
            return [self._public_operation(item) for item in operations]
        finally:
            store.close()
            lease.close()

    def mark_not_executed(self, run_id: str, call_id: str, evidence: str,
                          actor: str, *, confirmed: bool) -> dict[str, Any]:
        if confirmed is not True:
            raise CTFReconciliationError("explicit --confirm-not-executed is required")
        lease, store, state = self._open()
        try:
            self._require_ctf_session(store, state)
            session_id = state.runtime_journal_session_id
            operations = store.list_reconciliation_operations(session_id)
            operation = next((item for item in operations
                              if item["run_id"] == run_id and item["call_id"] == call_id), None)
            if operation is not None:
                same_turn = [item for item in store.list_tool_invocations(run_id)
                             if item["turn_id"] == operation["turn_id"]]
                if len(same_turn) != 1:
                    raise CTFReconciliationError(
                        "cannot reconcile a partially completed multi-tool CTF batch")
                continuation = {
                    "role": "user",
                    "content": ("Result:\n"
                                f"[tool_result call_id={call_id} name={operation['tool_name']} "
                                "status=not_executed]\n"
                                "Human confirmed this operation was not executed. "
                                "The original tool call was not replayed.\n\nNext tool call?"),
                }
            else:
                continuation = None
                invocation = self._resolved_invocation(
                    store, session_id, run_id, call_id)
                if invocation is None:
                    raise CTFReconciliationError("tool call is not awaiting reconciliation")
                same_turn = [item for item in store.list_tool_invocations(run_id)
                             if item["turn_id"] == invocation["turn_id"]]
                if len(same_turn) != 1:
                    raise CTFReconciliationError(
                        "cannot reconcile a partially completed multi-tool CTF batch")

            result = store.reconcile_tool_call(
                session_id, run_id, call_id, "not_executed", evidence, True, actor,
                continuation_message=continuation,
            )
            journal = CTFRunJournal(
                store, session_id, CTFRunJournal._run_lease_scope(self.database_path), [],
                owns_run_lease=False,
            )
            journal.mark_results_applied(run_id, [call_id])
            remaining = store.list_reconciliation_operations(session_id)
            state.pending_reconciliation = self._checkpoint_pending(
                state.pending_reconciliation, remaining, store, session_id, run_id, call_id)
            state.stop_reason = ("needs_reconciliation" if state.pending_reconciliation
                                 else "manual_reconciliation_recorded")
            state.write(self.checkpoint_path)
            return {
                "status": "reconciled", "idempotent": result["idempotent"],
                "run_id": run_id, "call_id": call_id,
                "authoritative_receipt": False, "automatic_replay": False,
                "remaining": [self._public_operation(item) for item in remaining],
                "checkpoint_stop_reason": state.stop_reason,
            }
        finally:
            store.close()
            lease.close()

    def reconcile_platform_submission(
            self, run_id: str, call_id: str,
            records: Sequence[Mapping[str, Any]], *,
            before_commit: Callable[[Mapping[str, Any], Mapping[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        lease, store, state = self._open()
        try:
            session = self._require_ctf_session(store, state)
            session_id = state.runtime_journal_session_id
            pending = next((item for item in store.list_reconciliation_operations(session_id)
                            if item["run_id"] == run_id and item["call_id"] == call_id), None)
            invocation = self._find_invocation(store, session_id, run_id, call_id)
            if invocation["name"] != "submit_flag":
                raise CTFReconciliationError(
                    "platform submission history only resolves submit_flag")
            if pending is not None:
                same_turn = [item for item in store.list_tool_invocations(run_id)
                             if item["turn_id"] == pending["turn_id"]]
                if len(same_turn) != 1:
                    raise CTFReconciliationError(
                        "cannot reconcile a partially completed multi-tool CTF batch")

            challenge_id = str(session["metadata"].get("challenge_id") or "")
            answer = self._answer_from_arguments(invocation["arguments"])
            if not answer:
                raise CTFReconciliationError("journaled submission has no answer value")
            question_id = self._effective_question_id(invocation["arguments"])
            started_at = (pending.get("started_at") if pending else None)
            if started_at is None:
                previous = invocation.get("result") or {}
                prior_receipt = previous.get("platform_receipt")
                if isinstance(prior_receipt, dict):
                    started_at = self._timestamp(str(prior_receipt.get("submitted_at") or ""))
            record = self._matching_platform_record(
                records, challenge_id, question_id, answer, started_at,
            )
            receipt = {
                "source": "ctfy_submissions_api", "record_id": str(record["id"]),
                "challenge_id": challenge_id, "question_id": question_id,
                "answer_sha256": hashlib.sha256(answer.encode("utf-8")).hexdigest(),
                "submitted_at": str(record["submitted_at"]),
                "correct": record["correct"],
            }
            outcome = "completed" if record["correct"] else "failed"
            output = ("✅ CORRECT — authenticated CTF platform history confirms this answer"
                      if record["correct"] else
                      "❌ WRONG — authenticated CTF platform history confirms rejection")
            continuation = {
                "role": "user",
                "content": ("Result:\n"
                            f"[tool_result call_id={call_id} name=submit_flag status={outcome}]\n"
                            f"{output}\n\nNext tool call?"),
            }
            if before_commit is not None:
                before_commit(receipt, record)
            stored = store.reconcile_tool_call(
                session_id, run_id, call_id, "completed",
                f"CTFY submissions history record {record['id']}", True,
                "ctfy-platform-api", continuation_message=continuation,
                platform_receipt=receipt,
            )
            journal = CTFRunJournal(
                store, session_id, CTFRunJournal._run_lease_scope(self.database_path), [],
                owns_run_lease=False,
            )
            journal.mark_results_applied(run_id, [call_id])
            remaining = store.list_reconciliation_operations(session_id)
            state.pending_reconciliation = self._checkpoint_pending(
                state.pending_reconciliation, remaining, store, session_id, run_id, call_id)
            state.stop_reason = ("needs_reconciliation" if state.pending_reconciliation
                                 else "manual_reconciliation_recorded")
            state.write(self.checkpoint_path)
            return {
                "status": "reconciled", "idempotent": stored["idempotent"],
                "run_id": run_id, "call_id": call_id,
                "platform_receipt": receipt, "automatic_replay": False,
                "remaining": [self._public_operation(item) for item in remaining],
                "checkpoint_stop_reason": state.stop_reason,
            }
        finally:
            store.close()
            lease.close()

    def _open(self) -> tuple[CTFWorkspaceLease, SQLiteRuntimeStore, RuntimeState]:
        if not self.database_path.is_file() or not self.checkpoint_path.is_file():
            raise CTFReconciliationError("CTF runtime journal or checkpoint is missing")
        try:
            value = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("checkpoint must be an object")
            state = RuntimeState.from_dict(value)
        except (OSError, AttributeError, TypeError, ValueError) as exc:
            raise CTFReconciliationError("CTF runtime checkpoint is unreadable") from exc
        if not state.runtime_journal_session_id:
            raise CTFReconciliationError("checkpoint has no CTF runtime journal identity")
        lease = CTFWorkspaceLease.acquire(self.database_path)
        if lease is None:
            raise CTFReconciliationError("CTF workspace is owned by an active run")
        try:
            store = SQLiteRuntimeStore(self.database_path)
        except (RuntimeStoreError, OSError):
            lease.close()
            raise
        return lease, store, state

    @staticmethod
    def _require_ctf_session(store: SQLiteRuntimeStore,
                             state: RuntimeState) -> Mapping[str, Any]:
        session = store.get_session(state.runtime_journal_session_id)
        if session is None:
            raise CTFReconciliationError("CTF runtime session is missing")
        metadata = session.get("metadata")
        if (not isinstance(metadata, dict) or metadata.get("domain") != "ctf"
                or metadata.get("runtime") != "core-v1"):
            raise CTFReconciliationError("runtime journal is not a CTF core session")
        if state.challenge_id and metadata.get("challenge_id") != state.challenge_id:
            raise CTFReconciliationError("checkpoint and CTF journal belong to different tasks")
        return session

    @staticmethod
    def _resolved_invocation(store: SQLiteRuntimeStore, session_id: str,
                             run_id: str, call_id: str) -> dict[str, Any] | None:
        if run_id not in {run["run_id"] for run in store.list_runs(session_id)}:
            return None
        invocation = next((item for item in store.list_tool_invocations(run_id)
                           if item["call_id"] == call_id), None)
        result = invocation.get("result") if invocation else None
        if (invocation and invocation["state"] == "reconciled_result_committed"
                and isinstance(result, dict)
                and (result.get("human_reported_outcome") == "not_executed"
                     or result.get("authoritative_receipt") is True)):
            return invocation
        return None

    @staticmethod
    def _find_invocation(store: SQLiteRuntimeStore, session_id: str,
                         run_id: str, call_id: str) -> dict[str, Any]:
        if run_id not in {run["run_id"] for run in store.list_runs(session_id)}:
            raise CTFReconciliationError("tool call does not belong to this CTF session")
        invocation = next((item for item in store.list_tool_invocations(run_id)
                           if item["call_id"] == call_id), None)
        if invocation is None:
            raise CTFReconciliationError("tool call is missing from the CTF journal")
        return invocation

    def _effective_question_id(self, arguments: Mapping[str, Any]) -> str:
        question_id = arguments.get("question_id")
        if isinstance(question_id, str) and question_id.strip():
            return question_id.strip()
        try:
            task = json.loads((self.work_dir / "task.json").read_text(encoding="utf-8"))
            questions = task.get("questions") if isinstance(task, dict) else None
        except (OSError, TypeError, ValueError):
            questions = None
        if isinstance(questions, list) and questions:
            first = questions[0]
            if isinstance(first, dict) and isinstance(first.get("id"), str):
                return first["id"]
        return "flag"

    @staticmethod
    def _answer_from_arguments(arguments: Mapping[str, Any]) -> str:
        for key in ("flag", "answer", "value", "text"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _matching_platform_record(self, records: Sequence[Mapping[str, Any]],
                                  challenge_id: str, question_id: str, answer: str,
                                  started_at: float | None) -> Mapping[str, Any]:
        if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
            raise CTFReconciliationError("platform response has no submission record list")
        try:
            task = json.loads((self.work_dir / "task.json").read_text(encoding="utf-8"))
            questions = task.get("questions") if isinstance(task, dict) else None
        except (OSError, TypeError, ValueError):
            questions = None
        multi_question = isinstance(questions, list) and len(questions) > 1
        matches = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            candidate = next((record.get(key) for key in
                              ("claimed_flag", "answer", "flag")
                              if isinstance(record.get(key), str)), "")
            if (str(record.get("challenge_id") or "") != challenge_id
                    or candidate.strip() != answer
                    or type(record.get("correct")) is not bool
                    or not isinstance(record.get("id"), (str, int))
                    or not str(record.get("id") or "").strip()
                    or not isinstance(record.get("submitted_at"), str)):
                continue
            row_question = record.get("question_id")
            if row_question is not None and str(row_question) != question_id:
                continue
            if multi_question and row_question is None:
                continue
            timestamp = self._timestamp(record["submitted_at"])
            if timestamp is None:
                continue
            if (record["correct"] is False and started_at is not None
                    and timestamp < started_at):
                continue
            if record["correct"] is False and started_at is None:
                continue
            matches.append((timestamp, record))
        if not matches:
            raise CTFReconciliationError(
                "no matching platform receipt was found; the operation remains unresolved")
        correct = [item for item in matches if item[1]["correct"] is True]
        return max(correct or matches, key=lambda item: item[0])[1]

    @staticmethod
    def _timestamp(value: str) -> float | None:
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return timestamp.timestamp()
        except (OverflowError, TypeError, ValueError):
            return None

    @classmethod
    def _checkpoint_pending(cls, checkpoint_items: list[dict[str, Any]],
                            database_items: list[dict[str, Any]],
                            store: SQLiteRuntimeStore, session_id: str, resolved_run: str,
                            resolved_call: str) -> list[dict[str, Any]]:
        pending_by_id = {(item["run_id"], item["call_id"]): item
                         for item in database_items}
        remaining: dict[tuple[str, str], dict[str, Any]] = {}
        for item in checkpoint_items:
            key = (str(item.get("run_id") or ""), str(item.get("call_id") or ""))
            if key == (resolved_run, resolved_call):
                continue
            if key in pending_by_id:
                remaining[key] = cls._checkpoint_item(pending_by_id[key])
            elif not cls._resolved_invocation(store, session_id, *key):
                # A checkpoint-only unknown effect cannot be discarded safely.
                raise CTFReconciliationError(
                    "checkpoint contains an unresolved operation missing from SQLite")
        for key, item in pending_by_id.items():
            remaining.setdefault(key, cls._checkpoint_item(item))
        return list(remaining.values())

    @staticmethod
    def _checkpoint_item(item: Mapping[str, Any]) -> dict[str, Any]:
        result = item.get("last_result") or {}
        return {
            "run_id": item["run_id"], "call_id": item["call_id"],
            "tool_name": item["tool_name"],
            "status": result.get("status", "unknown"),
        }

    @staticmethod
    def _public_operation(item: Mapping[str, Any]) -> dict[str, Any]:
        arguments = item.get("arguments") or {}
        answer = next((arguments.get(key) for key in ("flag", "answer", "value", "text")
                       if isinstance(arguments.get(key), str)), "")
        public = {
            "run_id": item["run_id"], "call_id": item["call_id"],
            "tool_name": item["tool_name"], "state": item["state"],
            "status": (item.get("last_result") or {}).get("status", "unknown"),
        }
        if isinstance(arguments.get("question_id"), str):
            public["question_id"] = arguments["question_id"]
        if answer:
            public["answer_sha256"] = hashlib.sha256(answer.strip().encode("utf-8")).hexdigest()
        return public


def read_submission_history(fetch: Callable[..., Mapping[str, Any]],
                            challenge_id: str) -> list[dict[str, Any]]:
    """Read a bounded, paginated platform history without accepting bad pages."""
    records: list[dict[str, Any]] = []
    page_size = 100
    for offset in range(0, 1000, page_size):
        response = fetch(challenge_id, limit=page_size, offset=offset)
        if not isinstance(response, Mapping) or response.get("error"):
            detail = (response.get("error", "invalid API response")
                      if isinstance(response, Mapping) else "invalid API response")
            raise CTFReconciliationError(f"platform history query failed: {detail}")
        page = _submission_rows(response)
        if page is None:
            raise CTFReconciliationError("platform response has no submission record list")
        records.extend(page)
        if len(page) < page_size:
            return records
    return records


def _submission_rows(value: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    for key in ("items", "submissions", "result", "data"):
        rows = value.get(key)
        if isinstance(rows, list) and all(isinstance(item, dict) for item in rows):
            return rows
        if isinstance(rows, Mapping):
            nested = _submission_rows(rows)
            if nested is not None:
                return nested
    return None
