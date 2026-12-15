"""Crash-safe SQLite journal binding for the CTF domain adapter."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from oi_core.contracts import ProtocolError, RequestStatus, RunRequest, SessionSpec
from oi_core.resources.leases import SessionLeaseRegistry
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from oi_core.storage_common import DomainEventConflict, RequestIdConflict, encode_json


class CTFJournalError(RuntimeError):
    def __init__(self, stop_reason: str, message: str, *,
                 pending_reconciliation: Sequence[Mapping[str, Any]] = ()):
        super().__init__(message)
        self.stop_reason = stop_reason
        self.pending_reconciliation = tuple(dict(item) for item in pending_reconciliation)


class CTFWorkspaceLease:
    """Serialize CTF startup and the full domain run before state is loaded."""

    def __init__(self, registry: SessionLeaseRegistry, scope: str):
        self._registry = registry
        self.scope = scope
        self._closed = False

    @classmethod
    def acquire(cls, path: str | Path) -> "CTFWorkspaceLease | None":
        database_path = Path(path).expanduser().resolve()
        scope = "ctf-workspace:" + str(database_path.parent)
        registry = SessionLeaseRegistry(str(database_path) + ".leases")
        lease_id = "domain-run:" + scope
        if not registry.try_acquire(lease_id):
            registry.close()
            return None
        return cls(registry, scope)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._registry.release("domain-run:" + self.scope)
        finally:
            self._registry.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class CTFRunJournal:
    """Keep CTF turns in one durable session and expose restart-safe outcomes."""

    RESULTS_APPLIED_EVENT = "ctf_tool_results_applied"
    TASK_STOP_KIND = "ctf_task_stopped"
    # Non-terminal pauses keep the task alive and resume on the next entry.
    NON_TERMINAL_STOP_REASONS = frozenset({"max_turns", "waiting_approval"})
    _EXECUTION_ID = re.compile(r"[A-Za-z0-9._-]{1,120}")
    RESULT_STATES = {
        "result_committed", "unknown_result_committed",
        "not_started_result_committed", "reconciled_result_committed",
    }

    def __init__(self, store: SQLiteRuntimeStore, session_id: str, run_lease_scope: str,
                 messages: list[dict[str, Any]], *, owns_run_lease: bool):
        self.store = store
        self.session_id = session_id
        self.run_lease_scope = run_lease_scope
        self.messages = messages
        self.owns_run_lease = owns_run_lease
        # E2 恢复提示：latest checkpoint 的 turn/budget/position；None 表示无快照。
        # 仅作提示，messages/DB 才是权威；未完成调用与待审批由调用账反查。
        self.checkpoint: dict[str, Any] | None = None
        self._closed = False

    @staticmethod
    def _run_lease_scope(path: str | Path) -> str:
        return "ctf-workspace:" + str(Path(path).expanduser().resolve().parent)

    @staticmethod
    def _result_sha256(result: Mapping[str, Any]) -> str:
        return hashlib.sha256(encode_json(dict(result)).encode("utf-8")).hexdigest()

    @staticmethod
    def _run_applied_digest(calls: Sequence[Mapping[str, Any]]) -> str:
        """Stable digest of one run's applied call ids and result fingerprints.

        输入该 run 的 invocation 列表；返回 sha256 摘要。digest 只覆盖 call_id 集合
        与结果指纹，不复制参数/明细（明细权威在 tool_invocations）。易误解点：结果为
        非 Mapping 时指纹记空串，保证未应用调用不会被误判为已应用。
        """
        rows = []
        for call in calls:
            result = call.get("result")
            result_hash = (CTFRunJournal._result_sha256(result)
                           if isinstance(result, Mapping) else "")
            rows.append((call["call_id"], result_hash))
        rows.sort()
        payload = "\n".join(f"{call_id}|{fingerprint}" for call_id, fingerprint in rows)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _fresh_session_id(path: str | Path, metadata: Mapping[str, Any]) -> str:
        workspace = str(Path(path).expanduser().resolve().parent)
        identity = "\0".join((
            workspace, str(metadata.get("domain") or ""),
            str(metadata.get("challenge_id") or ""),
            str(metadata.get("target_instance") or ""),
        ))
        return "ctf-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

    @classmethod
    def open(cls, path: str | Path, state: Any, state_path: str | Path,
             metadata: Mapping[str, Any], initial_messages: Sequence[Mapping[str, Any]],
             *, prior_work: bool,
             run_lease: CTFWorkspaceLease | None = None) -> "CTFRunJournal":
        try:
            session_spec = SessionSpec.from_dict(metadata)
        except (ProtocolError, TypeError) as exc:
            raise CTFJournalError(
                "runtime_journal_unknown" if prior_work else "runtime_journal_invalid",
                "CTF journal metadata has no valid SessionSpec",
            ) from exc
        if session_spec.domain != "ctf":
            raise CTFJournalError(
                "runtime_journal_invalid", "CTF journal metadata belongs to another domain",
            )
        session_id = str(getattr(state, "runtime_journal_session_id", "") or "")
        had_session_identity = bool(session_id)
        if not had_session_identity:
            if prior_work:
                raise CTFJournalError(
                    "runtime_journal_unknown",
                    "prior CTF work has no durable runtime journal identity",
                )
            session_id = cls._fresh_session_id(path, metadata)

        store: SQLiteRuntimeStore | None = None
        run_lease_scope = cls._run_lease_scope(path)
        owns_run_lease = run_lease is None
        try:
            store = SQLiteRuntimeStore(path)
            if run_lease is None:
                if not store.try_acquire_run_lease(run_lease_scope):
                    store.close()
                    raise CTFJournalError(
                        "runtime_journal_busy", "CTF task already has an active process owner",
                    )
            elif run_lease._closed or run_lease.scope != run_lease_scope:
                store.close()
                raise CTFJournalError(
                    "runtime_journal_invalid", "CTF workspace lease does not match its journal",
                )
            existing = store.get_session(session_id)
            if not had_session_identity:
                if existing is not None:
                    raise CTFJournalError(
                        "runtime_journal_unknown",
                        "CTF journal exists but the checkpoint has no matching session identity",
                    )
                state.runtime_journal_session_id = session_id
                try:
                    state.write(Path(state_path))
                except OSError as exc:
                    raise CTFJournalError(
                        "runtime_journal_error", "could not persist the CTF journal identity",
                    ) from exc
            if existing is None:
                if prior_work:
                    store.close()
                    raise CTFJournalError(
                        "runtime_journal_unknown",
                        "CTF runtime journal is missing for a checkpoint with prior work",
                    )
                store.create_session(session_id, metadata, initial_messages)
                return cls(store, session_id, run_lease_scope,
                           [dict(message) for message in initial_messages],
                           owns_run_lease=owns_run_lease)

            existing_metadata = existing["metadata"]
            if (isinstance(existing_metadata, dict) and
                    "context_window_tokens" not in existing_metadata):
                existing_metadata = {**existing_metadata, "context_window_tokens": None}
            if existing_metadata != dict(metadata):
                store.close()
                raise CTFJournalError(
                    "runtime_journal_invalid", "CTF runtime journal belongs to another task",
                )

            store.recover_interrupted(session_id)
            current = store.get_session(session_id)
            if current is None:
                store.close()
                raise CTFJournalError("runtime_journal_invalid", "CTF journal session disappeared")
            if current["status"] == "running":
                store.close()
                raise CTFJournalError("runtime_journal_busy", "CTF session has a live process owner")
            if current["status"] == "needs_reconciliation":
                pending = cls._pending_calls(store, session_id)
                store.close()
                raise CTFJournalError(
                    "needs_reconciliation", "CTF journal contains an unknown tool outcome",
                    pending_reconciliation=pending,
                )
            if current["status"] != "idle":
                store.close()
                raise CTFJournalError(
                    "runtime_journal_interrupted",
                    f"CTF journal stopped in state {current['status']}",
                )

            # C2：重启装载走 resume 口径——最新 summary 摘要 + 折叠区间之后的消息；
            # 原文仍可经 load_messages 审计。结果校验链、绑定与租约逻辑不变。
            messages = store.load_messages_for_resume(session_id)
            if not messages or not all(isinstance(item, dict) for item in messages):
                store.close()
                raise CTFJournalError("runtime_journal_invalid", "CTF journal has no valid history")
            cls._require_domain_results_applied(store, session_id)
            journal = cls(store, session_id, run_lease_scope, messages,
                          owns_run_lease=owns_run_lease)
            # E2 顺序：消息装载与结果校验链之后，再读 latest checkpoint 带出
            # turn/budget/position 提示；position 已按落盘条数夹取。此处不推导
            # 未完成调用与待审批，也不改动既有结果校验链。
            journal.checkpoint = store.latest_checkpoint_for_resume(session_id)
            return journal
        except CTFJournalError:
            if store is not None:
                store.close()
            raise
        except (RuntimeStoreError, OSError, ValueError) as exc:
            if store is not None:
                store.close()
            raise CTFJournalError(
                "runtime_journal_error", "could not load the CTF runtime journal",
            ) from exc

    _PENDING_STATES = ("unknown", "unknown_result_committed")

    @classmethod
    def _pending_calls(cls, store: SQLiteRuntimeStore,
                       session_id: str) -> list[dict[str, Any]]:
        """待定/待审批调用清单。优先按状态 SQL 过滤；旧桩无该方法时退回全遍历。

        职责：恢复与对账时取出尚未落定结果的调用。输入 store、session 标识；返回
        ``{run_id, call_id, tool_name, arguments, status, error, output}`` 列表。
        前置：session 存在。易误解点：状态口径固定为 ``_PENDING_STATES``；按状态查
        与全遍历结果集必须等价（有测试比对），归档与 D3 物化标记不经过本清单。
        """
        query = getattr(store, "list_pending_invocations", None)
        if callable(query):
            calls = query(session_id, cls._PENDING_STATES)
            pending: list[dict[str, Any]] = []
            for call in calls:
                result = call.get("result") or {}
                pending.append({
                    "run_id": call["run_id"], "call_id": call["call_id"],
                    "tool_name": call["name"], "arguments": call["arguments"],
                    "status": result.get("status", "unknown"),
                    "error": result.get("error", ""), "output": result.get("output", ""),
                })
            return pending
        # 兼容旧桩：无按状态查方法时保留全遍历，结果集与上面等价。
        pending = []
        for run in store.list_runs(session_id):
            for call in store.list_tool_invocations(run["run_id"]):
                if call["state"] not in cls._PENDING_STATES:
                    continue
                result = call.get("result") or {}
                pending.append({
                    "run_id": run["run_id"], "call_id": call["call_id"],
                    "tool_name": call["name"], "arguments": call["arguments"],
                    "status": result.get("status", "unknown"),
                    "error": result.get("error", ""), "output": result.get("output", ""),
                })
        return pending

    @classmethod
    def _scan_applied_events(cls, events: list[dict[str, Any]],
                             pending_run_ids: set[str]
                             ) -> tuple[set[tuple[str, str]], dict[tuple[str, str], str],
                                        dict[tuple[str, str], str]]:
        """Parse RESULTS_APPLIED markers for runs that fall back to a full scan.

        职责：回退路径下解析事件替换链。输入事件列表与待扫描 run 集合；返回
        (已应用 key 集合, 结果指纹表, 被取代指纹表)。前置：pending 内 run 的事件
        必须完整。易误解点：命中物化标记的 run 不在 pending，其事件行即便被归档也
        不参与解析，避免归档造成断链。
        """
        applied: set[tuple[str, str]] = set()
        result_hashes: dict[tuple[str, str], str] = {}
        superseded_hashes: dict[tuple[str, str], str] = {}
        for event in events:
            if event["kind"] != cls.RESULTS_APPLIED_EVENT:
                continue
            if event["run_id"] not in pending_run_ids:
                continue
            payload = event.get("payload")
            if not isinstance(payload, Mapping):
                raise CTFJournalError("runtime_journal_invalid", "invalid CTF result marker")
            call_ids = payload.get("call_ids", [])
            if (not isinstance(call_ids, list) or
                    any(not isinstance(item, str) or not item for item in call_ids) or
                    len(set(call_ids)) != len(call_ids)):
                raise CTFJournalError("runtime_journal_invalid", "invalid CTF result marker")
            marker_hashes = payload.get("result_sha256")
            if marker_hashes is not None:
                if (not isinstance(marker_hashes, Mapping) or
                        set(marker_hashes) != set(call_ids) or
                        any(not isinstance(value, str) or len(value) != 64 or
                            any(char not in "0123456789abcdef" for char in value)
                            for value in marker_hashes.values())):
                    raise CTFJournalError("runtime_journal_invalid", "invalid CTF result marker")
            supersedes = payload.get("supersedes_sha256", {})
            if (not isinstance(supersedes, Mapping) or
                    not set(supersedes).issubset(call_ids) or
                    any(not isinstance(value, str) or len(value) != 64 or
                        any(char not in "0123456789abcdef" for char in value)
                        for value in supersedes.values()) or
                    (supersedes and marker_hashes is None)):
                raise CTFJournalError("runtime_journal_invalid", "invalid CTF result marker")
            for call_id in call_ids:
                key = (event["run_id"], call_id)
                saved_hash = marker_hashes.get(call_id) if marker_hashes is not None else None
                previous_hash = result_hashes.get(key)
                superseded_hash = supersedes.get(call_id)
                if superseded_hash is not None:
                    if (previous_hash is None or previous_hash != superseded_hash or
                            saved_hash in {None, previous_hash}):
                        raise CTFJournalError(
                            "runtime_journal_invalid", "invalid CTF result replacement chain",
                        )
                    superseded_hashes[key] = superseded_hash
                elif saved_hash is not None and previous_hash not in {None, saved_hash}:
                    raise CTFJournalError(
                        "runtime_journal_invalid", "conflicting CTF result markers",
                    )
                applied.add(key)
                if saved_hash is not None:
                    result_hashes[key] = saved_hash
        return applied, result_hashes, superseded_hashes

    @classmethod
    def _require_domain_results_applied(cls, store: SQLiteRuntimeStore,
                                        session_id: str) -> None:
        runs = store.list_runs(session_id)
        invocations_by_run: dict[str, list[Mapping[str, Any]]] = {
            run["run_id"]: store.list_tool_invocations(run["run_id"]) for run in runs
        }
        # D3：按 run 比对物化标记 digest；命中且一致的 run 跳过事件替换链扫描。
        # 标记缺失、digest 不符的 run 回退全量扫描，通过后补写标记。
        pending_run_ids: set[str] = set()
        for run_id, calls in invocations_by_run.items():
            digest = cls._run_applied_digest(calls)
            marker = store.get_domain_results_marker(run_id)
            if marker is None or marker["digest"] != digest:
                pending_run_ids.add(run_id)

        applied, result_hashes, superseded_hashes = cls._scan_applied_events(
            store.list_events(session_id), pending_run_ids)
        for run_id, calls in invocations_by_run.items():
            if run_id not in pending_run_ids:
                applied.update((run_id, call["call_id"]) for call in calls)

        invocation_keys: set[tuple[str, str]] = set()
        invocations_by_key: dict[tuple[str, str], Mapping[str, Any]] = {}
        for run_id, calls in invocations_by_run.items():
            for call in calls:
                key = (run_id, call["call_id"])
                invocation_keys.add(key)
                invocations_by_key[key] = call
                if call["state"] not in cls.RESULT_STATES:
                    raise CTFJournalError(
                        "runtime_journal_interrupted",
                        "CTF journal has a tool call without a committed result",
                    )
                if key not in applied:
                    raise CTFJournalError(
                        "runtime_journal_interrupted",
                        "CTF tool result was not applied to domain state before interruption",
                    )
                expected_hash = result_hashes.get(key)
                if expected_hash is not None:
                    result = call.get("result")
                    if not isinstance(result, Mapping):
                        raise CTFJournalError(
                            "runtime_journal_invalid", "CTF tool result is missing or corrupt",
                        )
                    actual_hash = cls._result_sha256(result)
                    if actual_hash != expected_hash:
                        raise CTFJournalError(
                            "runtime_journal_invalid",
                            "CTF tool result changed after domain processing",
                        )
        if not applied.issubset(invocation_keys):
            raise CTFJournalError(
                "runtime_journal_invalid", "CTF result marker refers to an unknown call",
            )
        for key, previous_hash in superseded_hashes.items():
            invocation = invocations_by_key.get(key)
            result = invocation.get("result") if invocation is not None else None
            prior_result = (result.get("previous_uncertain_result")
                            if isinstance(result, Mapping) else None)
            if (invocation is None or
                    invocation.get("state") != "reconciled_result_committed" or
                    not isinstance(prior_result, Mapping) or
                    cls._result_sha256(prior_result) != previous_hash):
                raise CTFJournalError(
                    "runtime_journal_invalid", "CTF result replacement lacks a matching reconciliation",
                )
        # 回退扫描通过后补写标记；命中标记的 run 不重复写。
        for run_id in pending_run_ids:
            calls = invocations_by_run[run_id]
            store.upsert_domain_results_marker(
                run_id, len(calls), cls._run_applied_digest(calls))

    def mark_results_applied(self, run_id: str, call_ids: Iterable[str]) -> None:
        identifiers = list(dict.fromkeys(call_ids))
        if not identifiers:
            return
        if any(not isinstance(item, str) or not item for item in identifiers):
            raise ValueError("CTF result markers require non-empty call IDs")
        applied: set[tuple[str, str]] = set()
        recorded_hashes: dict[tuple[str, str], str] = {}
        for event in self.store.list_events(self.session_id):
            if event["kind"] != self.RESULTS_APPLIED_EVENT:
                continue
            payload = event["payload"]
            hashes = payload.get("result_sha256", {})
            for call_id in payload.get("call_ids", []):
                key = (event["run_id"], call_id)
                applied.add(key)
                if isinstance(hashes, Mapping) and call_id in hashes:
                    recorded_hashes[key] = hashes[call_id]
        invocations = {item["call_id"]: item
                       for item in self.store.list_tool_invocations(run_id)}
        hashes = {}
        supersedes = {}
        to_mark = []
        for call_id in identifiers:
            invocation = invocations.get(call_id)
            result = invocation.get("result") if invocation is not None else None
            if (invocation is None or invocation.get("state") not in self.RESULT_STATES or
                    not isinstance(result, Mapping)):
                raise RuntimeStoreError("CTF result marker has no committed tool result")
            result_hash = self._result_sha256(result)
            key = (run_id, call_id)
            previous_hash = recorded_hashes.get(key)
            if key in applied and previous_hash == result_hash:
                continue
            if key in applied and previous_hash is not None:
                prior_result = result.get("previous_uncertain_result")
                if (invocation.get("state") != "reconciled_result_committed" or
                        not isinstance(prior_result, Mapping) or
                        self._result_sha256(prior_result) != previous_hash):
                    raise RuntimeStoreError(
                        "CTF result changed without a matching reconciliation",
                    )
                supersedes[call_id] = previous_hash
            hashes[call_id] = result_hash
            to_mark.append(call_id)
        if not to_mark:
            return
        payload = {"call_ids": to_mark, "result_sha256": hashes}
        if supersedes:
            payload["supersedes_sha256"] = supersedes
        self.store.append_run_event(
            self.session_id, run_id, self.RESULTS_APPLIED_EVENT,
            payload,
        )

    def applied_tool_invocations(self) -> list[dict[str, Any]]:
        events = self.store.list_events(self.session_id)
        applied = {
            (event["run_id"], call_id)
            for event in events if event["kind"] == self.RESULTS_APPLIED_EVENT
            for call_id in event["payload"].get("call_ids", [])
        }
        result: list[dict[str, Any]] = []
        for run in self.store.list_runs(self.session_id):
            for call in self.store.list_tool_invocations(run["run_id"]):
                if (run["run_id"], call["call_id"]) in applied:
                    result.append({**call, "run_id": run["run_id"]})
        return result

    def bind_task_request(self, metadata: Mapping[str, Any],
                          timeout_seconds: float) -> RunRequest:
        """Record the whole CTF task once, without queueing another model input."""
        if not isinstance(metadata, Mapping):
            raise CTFJournalError("runtime_journal_invalid", "CTF task metadata is invalid")
        execution_id = str(metadata.get("execution_id") or "")
        if execution_id and self._EXECUTION_ID.fullmatch(execution_id) is None:
            raise CTFJournalError("runtime_journal_invalid", "invalid CTF execution id")
        session = self.store.get_session(self.session_id)
        stored_execution = ""
        if session is not None and isinstance(session.get("metadata"), Mapping):
            stored_execution = str(session["metadata"].get("execution_id") or "")
        if execution_id != stored_execution:
            raise CTFJournalError(
                "runtime_journal_invalid", "CTF execution id does not match the session",
            )
        fingerprint = str(metadata.get("task_fingerprint") or "")
        if (len(fingerprint) != 64 or
                any(char not in "0123456789abcdef" for char in fingerprint)):
            raise CTFJournalError("runtime_journal_invalid", "CTF task fingerprint is missing")
        challenge_id = metadata.get("challenge_id") or ""
        if (not isinstance(challenge_id, str) or len(challenge_id) > 128 or
                any(char.isspace() for char in challenge_id)):
            raise CTFJournalError("runtime_journal_invalid", "CTF challenge id is invalid")
        try:
            request = RunRequest(
                request_id=execution_id or self.session_id,
                session_id=self.session_id, operation="send",
                input_text=f"challenge:{challenge_id}\nfingerprint:{fingerprint}",
                timeout_seconds=timeout_seconds,
            )
        except ProtocolError as exc:
            raise CTFJournalError("runtime_journal_invalid", "CTF task request is invalid") from exc
        try:
            saved = self.store.accept_consumed_request(request)
        except RequestIdConflict as exc:
            raise CTFJournalError(
                "runtime_journal_invalid",
                "CTF task request id is already bound to different input",
            ) from exc
        except RuntimeStoreError as exc:
            raise CTFJournalError(
                "runtime_journal_error", "could not persist the CTF task request",
            ) from exc
        stored = saved.get("request")
        if not isinstance(stored, Mapping):
            raise CTFJournalError("runtime_journal_error", "CTF task request was not stored")
        try:
            return RunRequest.from_dict(stored)
        except ProtocolError as exc:
            raise CTFJournalError(
                "runtime_journal_error", "stored CTF task request is invalid",
            ) from exc

    def record_task_stop(self, stop_reason: str) -> None:
        """Record one terminal task reason. A different reason does not replace it."""
        if (not isinstance(stop_reason, str) or not stop_reason.strip() or
                len(stop_reason) > 64 or any(char.isspace() for char in stop_reason)):
            raise CTFJournalError("runtime_journal_invalid", "CTF stop reason is invalid")
        if stop_reason in self.NON_TERMINAL_STOP_REASONS:
            # A turn-limit or approval pause is not a terminal stop. Mirroring
            # it would make the real terminal reason conflict on resume.
            return
        request = self._stored_task_request()
        if request is None:
            raise CTFJournalError(
                "runtime_journal_invalid", "CTF task stop has no bound request",
            )
        source_event_id = "ctf-task-stop:" + request.request_id
        identity = {
            "domain": "ctf", "session_id": self.session_id,
            "request_id": request.request_id, "stop_reason": stop_reason,
        }
        source_sha256 = hashlib.sha256(encode_json(identity).encode("utf-8")).hexdigest()
        payload = {
            "source_event_id": source_event_id,
            "source_event_sha256": source_sha256,
            "source_kind": self.TASK_STOP_KIND,
            "request_id": request.request_id,
            "stop_reason": stop_reason,
        }
        try:
            self.store.record_domain_event(
                "ctf", self.session_id, source_event_id, self.TASK_STOP_KIND,
                source_sha256, payload,
            )
        except DomainEventConflict as exc:
            raise CTFJournalError(
                "runtime_journal_invalid",
                "CTF task stop reason conflicts with the recorded reason",
            ) from exc
        except RuntimeStoreError as exc:
            raise CTFJournalError(
                "runtime_journal_error", "could not persist the CTF task stop",
            ) from exc

    def task_status(self) -> RequestStatus:
        """Project the task request. Acceptance stays with the host receipt."""
        request = self._stored_task_request()
        if request is None:
            raise CTFJournalError("runtime_journal_invalid", "CTF task request is missing")
        session = self.store.get_session(self.session_id)
        if session is None:
            raise CTFJournalError("runtime_journal_invalid", "CTF journal session disappeared")
        try:
            return RequestStatus(
                request_id=request.request_id, authority="runtime",
                owner_id=self.session_id, phase=self._task_stop_reason() or session["status"],
                run_id="", domain_outcome=None,
            )
        except ProtocolError as exc:
            raise CTFJournalError(
                "runtime_journal_invalid", "CTF task status cannot be projected",
            ) from exc

    def _stored_task_request(self) -> RunRequest | None:
        execution_id = ""
        session = self.store.get_session(self.session_id)
        if session is not None:
            metadata = session.get("metadata")
            if isinstance(metadata, Mapping):
                execution_id = str(metadata.get("execution_id") or "")
        request_id = execution_id or self.session_id
        saved = self.store.get_session_input(self.session_id, request_id)
        if saved is None or not isinstance(saved.get("request"), Mapping):
            return None
        return RunRequest.from_dict(saved["request"])

    def _task_stop_reason(self) -> str:
        request = self._stored_task_request()
        if request is None:
            return ""
        source_event_id = "ctf-task-stop:" + request.request_id
        for event in self.store.list_domain_events("ctf", self.session_id):
            if (event["kind"] == self.TASK_STOP_KIND and
                    event["source_event_id"] == source_event_id):
                reason = event["payload"].get("stop_reason")
                return reason if isinstance(reason, str) else ""
        return ""

    def resume_hints(self) -> dict[str, Any]:
        """消费 latest checkpoint：返回 turn/position/预算提示视图；无快照返回空提示。

        职责：把 open 时读到的 ``self.checkpoint`` 降级为领域装配可用的提示，消掉只写
        不读的死字段。输入无；输出 dict：``turn``（无则 None）、``position``、
        ``message_count``、``position_clamped``、``budget``（原始预算 dict，可能为空）。
        前置：journal 已 open。易误解点：这里只读提示，未完成调用与待审批不在此推导
        （由调用账/审批账反查），也不改写消息或调用状态；messages/DB 才是权威，
        checkpoint 只作加速提示。
        """
        checkpoint = self.checkpoint
        if not isinstance(checkpoint, Mapping):
            return {"turn": None, "position": None, "message_count": None,
                    "position_clamped": False, "budget": {}}
        state = checkpoint.get("state")
        state = state if isinstance(state, Mapping) else {}
        budget = state.get("budget")
        turn = state.get("turn")
        return {
            "turn": turn if isinstance(turn, int) and turn >= 0 else None,
            "position": state.get("message_position"),
            "message_count": checkpoint.get("message_count"),
            "position_clamped": bool(checkpoint.get("position_clamped")),
            "budget": dict(budget) if isinstance(budget, Mapping) else {},
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.owns_run_lease:
                self.store.release_run_lease(self.run_lease_scope)
        finally:
            self.store.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
