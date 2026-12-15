"""Local chat controls for explicitly reconciling unknown tool outcomes."""
from __future__ import annotations


class ChatReconciliationMixin:
    def pending_reconciliations(self) -> list[dict]:
        if self.store is None:
            return []
        return self.store.list_reconciliation_operations(self.session_id)

    def reconcile_tool_call(self, run_id: str, call_id: str, outcome: str,
                            evidence: str, confirmed: bool, actor: str) -> dict:
        if self.store is None:
            raise RuntimeError("tool reconciliation requires the runtime journal")
        with self._lock:
            if self._busy:
                raise RuntimeError("wait for the active run to stop before reconciling")
            if self._shutting_down:
                raise RuntimeError("cannot reconcile while the chat is shutting down")
            result = self.store.reconcile_tool_call(
                self.session_id, run_id, call_id, outcome, evidence, confirmed, actor,
                ui_state={
                    "busy": False,
                    "queue": [text for _, text in self._queue],
                    "steers": [text for _, text in self._steers],
                },
            )
            self.messages[:] = self.store.load_messages(self.session_id)
            session = self.store.get_session(self.session_id)
            self._reconciliation_only = bool(
                session and session["status"] == "needs_reconciliation")
            self._approval_only = bool(session and session["status"] == "waiting_approval")
            pending = self.store.pending_session_inputs(self.session_id)
            self._queue = [(item["input_id"], item["text"]) for item in pending
                           if item["kind"] != "steer"]
            self._steers = [(item["input_id"], item["text"]) for item in pending
                            if item["kind"] == "steer"]
            event = result.get("event")
            if event is not None:
                self._event_sequence = event["sequence"]
                self._events.append(event)
                if len(self._events) > 2000:
                    del self._events[:-2000]
                self._event_cond.notify_all()
            return result
