"""Durable, idempotent input acceptance for the local chat session."""
from __future__ import annotations

import threading
from uuid import uuid4

from agent_runtime.contracts import ProtocolError
from agent_runtime.request_status import from_session_input
from agent_runtime.storage_common import RequestIdConflict, RuntimeStoreError
from local_chat_session import local_chat_run_request


class ChatInputMixin:
    def _make_request(self, text: str, request_id: str | None, operation: str):
        request_id = uuid4().hex if request_id is None else request_id
        return local_chat_run_request(
            self.session_id, request_id, text, operation,
            max_turns=self.max_tool_steps,
            max_request_attempts=self.max_request_attempts,
            max_model_tokens=self.max_model_tokens,
            timeout_seconds=self.run_timeout_seconds,
        )

    def _check_duplicate_request(self, request) -> str | None:
        if self.store is None:
            return None
        existing = self.store.get_session_input(self.session_id, request.request_id)
        if existing is None:
            return None
        if (existing["text"] == request.input_text and
                existing["request"] == request.to_dict()):
            return "duplicate"
        return "request_conflict"

    def submit(self, text: str, *, request_id: str | None = None) -> str:
        """Start a turn or queue it once under its caller-supplied idempotency key."""
        if not isinstance(text, str):
            return "invalid_request"
        if not text.strip():
            return "empty"
        if chr(0xFFFD) in text:
            # A replacement character means an upstream paste or attachment
            # lost its encoding. Sending it teaches the model a corrupted
            # task description that no later compaction can repair.
            return "invalid_text"
        try:
            request = self._make_request(text, request_id, "send")
        except ProtocolError:
            return "invalid_request"
        show_text = ""
        with self._lock:
            if self.store:
                try:
                    prior = self._check_duplicate_request(request)
                except RuntimeStoreError:
                    return "persistence_error"
                if prior:
                    return prior
            if self._shutting_down:
                return "shutting_down"
            if self._approval_only:
                return "waiting_approval"
            if getattr(self, "_reconciliation_only", False):
                return "needs_reconciliation"
            input_id = request.request_id
            if self._busy:
                self._queue.append((input_id, text))
                try:
                    accepted = self._push(
                        {"kind": "queued", "text": text, "request_id": input_id},
                        input_record=(input_id, "queue", text), input_request=request)
                except RequestIdConflict:
                    self._queue.pop()
                    return "request_conflict"
                except Exception:
                    self._queue.pop()
                    return "persistence_error"
                if not accepted:
                    self._queue.pop()
                    return "duplicate"
                return "queued"
            if self._queue:
                self._queue.append((input_id, text))
                try:
                    accepted = self._push(
                        {"kind": "queued", "text": text, "request_id": input_id},
                        input_record=(input_id, "queue", text), input_request=request)
                except RequestIdConflict:
                    self._queue.pop()
                    return "request_conflict"
                except Exception:
                    self._queue.pop()
                    return "persistence_error"
                if not accepted:
                    self._queue.pop()
                    return "duplicate"
                input_id, text = self._queue.pop(0)
                self._busy = True
                self._cancel_event.clear()
                try:
                    self._push({"kind": "you", "text": text, "resumed": True})
                except Exception:
                    self._queue.insert(0, (input_id, text))
                    self._busy = False
                    return "queued"
                show_text = text
                start_thread = (text, input_id)
                status = "queued"
            else:
                self._cancel_event.clear()
                self._busy = True
                try:
                    accepted = self._push(
                        {"kind": "you", "text": text, "request_id": input_id},
                        input_record=(input_id, "active", text), input_request=request)
                except RequestIdConflict:
                    self._busy = False
                    return "request_conflict"
                except Exception:
                    self._busy = False
                    return "persistence_error"
                if not accepted:
                    self._busy = False
                    return "duplicate"
                show_text = text
                start_thread = (text, input_id)
                status = "started"
        if show_text:
            self._show_input_events([{"kind": "you", "text": show_text}])
        threading.Thread(target=self._worker, args=start_thread, daemon=True).start()
        return status

    def steer(self, text: str, *, request_id: str | None = None) -> str:
        """Insert guidance once, or promote the newest queued request when blank."""
        if not isinstance(text, str):
            return "invalid_request"
        if text.strip() and chr(0xFFFD) in text:
            return "invalid_text"
        request = None
        if text.strip():
            try:
                request = self._make_request(text, request_id, "steer")
            except ProtocolError:
                return "invalid_request"
        elif request_id is not None:
            return "invalid_request"
        with self._lock:
            if request is not None and self.store:
                try:
                    prior = self._check_duplicate_request(request)
                except RuntimeStoreError:
                    return "persistence_error"
                if prior:
                    return prior
            if self._shutting_down:
                return "shutting_down"
            if self._approval_only:
                return "waiting_approval"
            if getattr(self, "_reconciliation_only", False):
                return "needs_reconciliation"
            if text.strip():
                input_id = request.request_id
                shown, status = text, "steered"
                self._steers.append((input_id, text))
                input_record = (input_id, "steer", text)
            elif self._queue:
                input_id, shown = self._queue.pop()
                self._steers.append((input_id, shown))
                status = "promoted"
                input_record = None
            else:
                return "empty"
            try:
                accepted = self._push(
                    {"kind": "steer", "text": shown, "status": status,
                     **({"request_id": input_id} if request is not None else {})},
                    input_record=input_record, input_request=request)
            except RequestIdConflict:
                self._steers.pop()
                return "request_conflict"
            except Exception:
                if status == "steered":
                    self._steers.pop()
                else:
                    self._steers.pop()
                    self._queue.append((input_id, shown))
                return "persistence_error"
            if not accepted:
                self._steers.pop()
                return "duplicate"
            return status

    def request_status(self, request_id: str) -> dict | None:
        if self.store is None:
            return None
        if not isinstance(request_id, str) or not request_id:
            return None
        result = self.store.get_session_input(self.session_id, request_id)
        if result is None:
            return None
        status = {name: result[name] for name in
                  ("request_id", "status", "run_id", "run_status", "kind")}
        status["request_status"] = from_session_input(result).to_dict()
        return status
