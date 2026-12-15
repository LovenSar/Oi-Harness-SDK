"""Thread-safe request-attempt and estimated-token admission for one run."""
from __future__ import annotations

import json
import math
import statistics
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path


class RequestAttemptBudget:
    """Atomically admit model attempts and conservatively reserve run tokens."""

    def __init__(self, max_attempts: int | None = None,
                 max_tokens: int | None = None, *,
                 initial_attempts: int = 0,
                 initial_tokens_used: int = 0,
                 on_reserve: Callable[[int, int, int], bool | None] | None = None,
                 on_settle: Callable[[int], None] | None = None,
                 on_attempt_admit: Callable[[int], bool | None] | None = None,
                 on_begin_request: Callable[[], bool | None] | None = None) -> None:
        if max_attempts is not None and (type(max_attempts) is not int or max_attempts < 0):
            raise ValueError("max_attempts must be a non-negative integer or None")
        if max_tokens is not None and (type(max_tokens) is not int or max_tokens < 0):
            raise ValueError("max_tokens must be a non-negative integer or None")
        if type(initial_attempts) is not int or initial_attempts < 0:
            raise ValueError("initial_attempts must be a non-negative integer")
        if type(initial_tokens_used) is not int or initial_tokens_used < 0:
            raise ValueError("initial_tokens_used must be a non-negative integer")
        if on_reserve is not None and not callable(on_reserve):
            raise TypeError("on_reserve must be callable or None")
        if on_settle is not None and not callable(on_settle):
            raise TypeError("on_settle must be callable or None")
        if on_attempt_admit is not None and not callable(on_attempt_admit):
            raise TypeError("on_attempt_admit must be callable or None")
        if on_begin_request is not None and not callable(on_begin_request):
            raise TypeError("on_begin_request must be callable or None")
        if on_reserve is not None and (on_attempt_admit is not None
                                       or on_begin_request is not None):
            raise ValueError("on_reserve and parent admission hooks cannot both own admission")
        self.max_attempts = max_attempts
        self.max_tokens = max_tokens
        self._attempts_used = initial_attempts
        self._tokens_used = initial_tokens_used
        self._tokens_reserved = 0
        self._request_tokens_reserved = 0
        self._request_active = False
        self._last_exhausted_reason = ""
        self._revoked_reason = ""
        self._on_reserve = on_reserve
        self._on_begin_request = on_begin_request
        self._settlement_hooks = [] if on_settle is None else [on_settle]
        self._attempt_admission_hooks = (
            [] if on_attempt_admit is None else [on_attempt_admit])
        self._nested_reservations: dict[str, dict[str, int | None | bool]] = {}
        self._nested_attempts_reserved = 0
        self._nested_tokens_reserved = 0
        self._lock = threading.Lock()
        self._revoke_requested = threading.Event()
        self._revoke_hooks_done = threading.Event()
        self._revoke_hooks_started = False
        self._revoke_hooks_failed = False
        if not self._settlement_hooks:
            self._revoke_hooks_done.set()

    def begin_request(self) -> None:
        if self._revoke_requested.is_set() or self.max_tokens is None:
            return
        with self._lock:
            if self._revoke_requested.is_set() or self._revoked_reason:
                return
            if self._request_active:
                raise RuntimeError("a model token reservation is already active")
            self._request_active = True
            self._request_tokens_reserved = 0
            if self._on_begin_request is not None:
                try:
                    admitted = self._on_begin_request()
                except Exception:
                    admitted = False
                if admitted is False:
                    self._request_active = False
                    self._request_tokens_reserved = 0
                    self._revoked_reason = "parent_budget"
                    self._last_exhausted_reason = self._revoked_reason
            if self._revoke_requested.is_set():
                self._request_active = False
                self._request_tokens_reserved = 0
                self._last_exhausted_reason = (
                    self._revoked_reason or "revocation_pending")

    @property
    def request_active(self) -> bool:
        with self._lock:
            return self._request_active

    def _persist_locked(self) -> bool:
        """Persist aggregate usage and token reservations while holding the lock."""
        if self._on_reserve is None:
            return True
        try:
            persisted = self._on_reserve(
                self._attempts_used, self._tokens_used,
                self._tokens_reserved + self._nested_tokens_reserved)
        except Exception:
            persisted = False
        if persisted is False:
            self._last_exhausted_reason = "persistence"
            return False
        return True

    def add_nested_hooks(self, *, on_attempt_admit: Callable[[int], bool | None],
                         on_settle: Callable[[int], None]) -> None:
        """Bind one derived budget to its parent quota before the child runs."""
        if not callable(on_attempt_admit) or not callable(on_settle):
            raise TypeError("nested budget hooks must be callable")
        with self._lock:
            if (self._attempts_used or self._tokens_used or self._tokens_reserved
                    or self._request_active):
                raise RuntimeError("nested budget hooks must be bound before use")
            if (self._on_reserve is not None or self._on_begin_request is not None
                    or self._attempt_admission_hooks):
                raise ValueError("nested budget already has an admission owner")
            self._attempt_admission_hooks.append(on_attempt_admit)
            self._settlement_hooks.append(on_settle)
            self._revoke_hooks_done.clear()

    def reserve_nested_budget(self, child_id: str, *,
                              requested_attempts: int | None,
                              requested_tokens: int | None) -> tuple[int | None, int | None]:
        """Atomically reserve a child's full remaining attempts and token ceiling."""
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id must be a non-empty string")
        for name, value in (("requested_attempts", requested_attempts),
                            ("requested_tokens", requested_tokens)):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a non-negative integer or None")
        with self._lock:
            if self._revoked_reason or self._revoke_requested.is_set():
                raise RuntimeError("parent budget is revoked")
            if child_id in self._nested_reservations:
                raise ValueError("child budget reservation already exists")
            available_attempts = (
                None if self.max_attempts is None else max(
                    0, self.max_attempts - self._attempts_used
                    - self._nested_attempts_reserved))
            available_tokens = (
                None if self.max_tokens is None else max(
                    0, self.max_tokens - self._tokens_used - self._tokens_reserved
                    - self._nested_tokens_reserved))
            attempts_limit = (
                requested_attempts if available_attempts is None else
                available_attempts if requested_attempts is None else
                min(requested_attempts, available_attempts))
            tokens_limit = (
                requested_tokens if available_tokens is None else
                available_tokens if requested_tokens is None else
                min(requested_tokens, available_tokens))
            reservation = {
                "attempts_limit": attempts_limit,
                "attempts_remaining": attempts_limit,
                "attempts_admitted": 0,
                "tokens_limit": tokens_limit,
                "tokens_remaining": tokens_limit,
                "tokens_charged": 0,
                "settled": False,
            }
            self._nested_reservations[child_id] = reservation
            if attempts_limit is not None:
                self._nested_attempts_reserved += attempts_limit
            if tokens_limit is not None:
                self._nested_tokens_reserved += tokens_limit
            if not self._persist_locked():
                self._nested_reservations.pop(child_id, None)
                if attempts_limit is not None:
                    self._nested_attempts_reserved -= attempts_limit
                if tokens_limit is not None:
                    self._nested_tokens_reserved -= tokens_limit
                raise RuntimeError("child budget reservation could not be persisted")
            return attempts_limit, tokens_limit

    def admit_nested_attempt(self, child_id: str) -> bool:
        """Consume one parent's reserved attempt before a child calls its provider."""
        with self._lock:
            reservation = self._nested_reservations.get(child_id)
            if (self._revoked_reason or self._revoke_requested.is_set()
                    or reservation is None or reservation["settled"]):
                self._last_exhausted_reason = self._revoked_reason or "parent_budget"
                return False
            if (self.max_attempts is not None
                    and self._attempts_used + self._nested_attempts_reserved
                    > self.max_attempts):
                self._last_exhausted_reason = "request_attempts"
                return False
            if (self.max_tokens is not None
                    and self._tokens_used + self._tokens_reserved
                    + self._nested_tokens_reserved > self.max_tokens):
                self._last_exhausted_reason = "model_tokens"
                return False
            remaining = reservation["attempts_remaining"]
            if remaining is not None and remaining <= 0:
                self._last_exhausted_reason = "request_attempts"
                return False
            if remaining is not None:
                reservation["attempts_remaining"] = remaining - 1
                self._nested_attempts_reserved -= 1
            reservation["attempts_admitted"] = int(reservation["attempts_admitted"]) + 1
            self._attempts_used += 1
            if not self._persist_locked():
                self._attempts_used -= 1
                reservation["attempts_admitted"] = int(reservation["attempts_admitted"]) - 1
                if remaining is not None:
                    reservation["attempts_remaining"] = remaining
                    self._nested_attempts_reserved += 1
                return False
            return True

    def settle_nested_tokens(self, child_id: str, tokens: int) -> bool:
        """Move known child token usage from its reservation onto the parent ledger."""
        if type(tokens) is not int or tokens < 0:
            raise ValueError("tokens must be a non-negative integer")
        with self._lock:
            reservation = self._nested_reservations.get(child_id)
            if reservation is None or reservation["settled"]:
                return False
            remaining = reservation["tokens_remaining"]
            if remaining is not None:
                released = min(tokens, remaining)
                reservation["tokens_remaining"] = remaining - released
                self._nested_tokens_reserved -= released
            reservation["tokens_charged"] = int(reservation["tokens_charged"]) + tokens
            self._tokens_used += tokens
            persisted = self._persist_locked()
            if not persisted:
                self._revoked_reason = "persistence"
            return persisted

    def settle_nested_budget(self, child_id: str, *,
                             attempts: int | None, tokens: int | None,
                             usage_known: bool = True) -> bool:
        """Release a terminal child's unused ceiling or conservatively charge unknown use."""
        if type(usage_known) is not bool:
            raise TypeError("usage_known must be a boolean")
        for name, value in (("attempts", attempts), ("tokens", tokens)):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a non-negative integer or None")
        with self._lock:
            reservation = self._nested_reservations.get(child_id)
            if reservation is None or reservation["settled"]:
                return False

            admitted = int(reservation["attempts_admitted"])
            attempts_remaining = reservation["attempts_remaining"]
            attempts_delta = (0 if attempts is None
                              else max(0, attempts - admitted))
            additional_attempts = attempts_delta
            if not usage_known and attempts_remaining is not None:
                additional_attempts = max(additional_attempts, attempts_remaining)
            self._attempts_used += additional_attempts
            if attempts_remaining is not None:
                self._nested_attempts_reserved -= attempts_remaining
                reservation["attempts_remaining"] = 0

            charged_tokens = int(reservation["tokens_charged"])
            tokens_remaining = reservation["tokens_remaining"]
            token_delta = (0 if tokens is None
                           else max(0, tokens - charged_tokens))
            additional_tokens = token_delta
            if not usage_known and tokens_remaining is not None:
                additional_tokens = max(additional_tokens, tokens_remaining)
            self._tokens_used += additional_tokens
            if tokens_remaining is not None:
                self._nested_tokens_reserved -= tokens_remaining
                reservation["tokens_remaining"] = 0
            reservation["settled"] = True
            persisted = self._persist_locked()
            if not persisted:
                self._revoked_reason = "persistence"
            return persisted

    def nested_usage(self, child_id: str) -> dict[str, int | None] | None:
        """Return parent-observed usage for a child without exposing its ledger entry."""
        with self._lock:
            reservation = self._nested_reservations.get(child_id)
            if reservation is None:
                return None
            return {
                "attempts": int(reservation["attempts_admitted"]),
                "tokens": int(reservation["tokens_charged"]),
            }

    def _mark_revoked_locked(self, reason: str) -> tuple[int, tuple[Callable[[int], None], ...]]:
        if self._revoked_reason:
            if not self._revoke_hooks_started:
                self._revoke_hooks_done.set()
            return 0, ()
        self._revoked_reason = reason.strip()[:120]
        charged = 0
        if self.max_tokens is not None:
            charged = (self._request_tokens_reserved
                       if self._request_active else self._tokens_reserved)
            self._tokens_reserved = max(0, self._tokens_reserved - charged)
            self._tokens_used += charged
            self._request_active = False
            self._request_tokens_reserved = 0
        self._last_exhausted_reason = self._revoked_reason
        hooks = tuple(self._settlement_hooks) if charged else ()
        if hooks:
            self._revoke_hooks_started = True
        else:
            self._revoke_hooks_done.set()
        return charged, hooks

    def revoke(self, reason: str = "revoked") -> int:
        """Seal admission and synchronously settle any active reservation."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        self._revoke_requested.set()
        with self._lock:
            charged, hooks = self._mark_revoked_locked(reason)
        try:
            for hook in hooks:
                hook(charged)
        except BaseException:
            with self._lock:
                self._revoke_hooks_failed = True
            raise
        finally:
            if hooks:
                self._revoke_hooks_done.set()
        return charged

    def revoke_bounded(self, reason: str = "revoked", *,
                       timeout: float = 1.0) -> tuple[int, bool]:
        """Fence admission and wait at most ``timeout`` for settlement hooks.

        The reservation is charged locally before hooks run. If a parent-owned
        hook stalls, its outstanding nested reservation remains conservative and
        callers receive ``False`` instead of waiting without a bound.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be a finite non-negative number")
        self._revoke_requested.set()
        deadline = time.monotonic() + float(timeout)
        if not self._lock.acquire(timeout=max(0.0, float(timeout))):
            return 0, False
        try:
            charged, hooks = self._mark_revoked_locked(reason)
        finally:
            self._lock.release()
        if hooks:
            def settle() -> None:
                try:
                    for hook in hooks:
                        hook(charged)
                except BaseException:
                    with self._lock:
                        self._revoke_hooks_failed = True
                finally:
                    self._revoke_hooks_done.set()

            thread = threading.Thread(target=settle, name="budget-settlement",
                                      daemon=True)
            try:
                thread.start()
            except RuntimeError:
                with self._lock:
                    self._revoke_hooks_failed = True
                self._revoke_hooks_done.set()
        remaining = max(0.0, deadline - time.monotonic())
        completed = self._revoke_hooks_done.wait(remaining)
        with self._lock:
            successful = completed and not self._revoke_hooks_failed
        return charged, successful

    @property
    def revoked_reason(self) -> str:
        with self._lock:
            return self._revoked_reason

    def reserve_attempt(self, token_reservation: int = 0) -> bool:
        """Admit one model attempt and optionally reserve estimated tokens.

        Ordering contract: with a token limit configured, begin_request() must
        run first, because reservations are settled against an active request.
        Rejection never consumes quota: a persistence veto rolls back both the
        attempt counter and the token reservation, so retries cannot pay twice.
        """
        if type(token_reservation) is not int or token_reservation < 0:
            raise ValueError("token_reservation must be a non-negative integer")
        if self._revoke_requested.is_set():
            return False
        with self._lock:
            if self._revoke_requested.is_set() or self._revoked_reason:
                self._last_exhausted_reason = self._revoked_reason
                return False
            if (self.max_attempts is not None
                    and self._attempts_used + self._nested_attempts_reserved
                    >= self.max_attempts):
                self._last_exhausted_reason = "request_attempts"
                return False
            if self.max_tokens is not None and not self._request_active:
                raise RuntimeError("begin_request must precede token-budget admission")
            if (self.max_tokens is not None
                    and self._tokens_used + self._tokens_reserved
                    + self._nested_tokens_reserved >= self.max_tokens):
                self._last_exhausted_reason = "model_tokens"
                return False
            if (self.max_tokens is not None
                    and self._tokens_used + self._tokens_reserved
                    + self._nested_tokens_reserved + token_reservation
                    > self.max_tokens):
                self._last_exhausted_reason = "model_tokens"
                return False
            self._attempts_used += 1
            self._last_exhausted_reason = ""
            if self.max_tokens is not None:
                self._tokens_reserved += token_reservation
                if self._request_active:
                    self._request_tokens_reserved += token_reservation
            if self._on_reserve is not None and not self._persist_locked():
                # A rejected reservation must not consume admission quota;
                # otherwise a retrying caller burns attempts twice.
                self._attempts_used -= 1
                if self.max_tokens is not None:
                    self._tokens_reserved -= token_reservation
                    self._request_tokens_reserved -= token_reservation
                return False
            if self._attempt_admission_hooks:
                try:
                    admitted = self._attempt_admission_hooks[0](token_reservation)
                except Exception:
                    admitted = False
                if admitted is False:
                    self._attempts_used -= 1
                    if self.max_tokens is not None:
                        self._tokens_reserved -= token_reservation
                        self._request_tokens_reserved -= token_reservation
                    self._last_exhausted_reason = "parent_budget"
                    return False
            if self._revoke_requested.is_set():
                self._attempts_used -= 1
                if self.max_tokens is not None:
                    self._tokens_reserved -= token_reservation
                    self._request_tokens_reserved -= token_reservation
                self._last_exhausted_reason = (
                    self._revoked_reason or "revocation_pending")
                return False
            return True

    def settle_request(self, input_tokens: int | None,
                       output_tokens: int | None) -> int:
        """Settle actual usage, or charge the reservation when usage is unknown."""
        if self.max_tokens is None:
            return 0
        for name, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a non-negative integer or None")
        with self._lock:
            if (self._revoke_requested.is_set() or not self._request_active
                    or self._revoked_reason):
                return 0
            reserved = self._request_tokens_reserved
            self._tokens_reserved = max(0, self._tokens_reserved - reserved)
            charged = (input_tokens + output_tokens
                       if input_tokens is not None and output_tokens is not None else reserved)
            self._tokens_used += charged
            self._request_active = False
            self._request_tokens_reserved = 0
        for hook in tuple(self._settlement_hooks):
            # Nested usage is reported to the parent only after provider usage
            # has been settled (or the reservation is charged conservatively).
            hook(charged)
        return charged

    def charge_nested_tokens(self, tokens: int) -> int:
        """Charge tokens a nested budget settled onto this budget."""
        if type(tokens) is not int or tokens < 0:
            raise ValueError("tokens must be a non-negative integer")
        with self._lock:
            if self.max_tokens is None:
                return 0
            self._tokens_used += tokens
            return self._tokens_used

    @property
    def attempts_used(self) -> int:
        with self._lock:
            return self._attempts_used

    @property
    def tokens_used(self) -> int:
        with self._lock:
            return self._tokens_used

    @property
    def attempts_remaining(self) -> int | None:
        with self._lock:
            if self.max_attempts is None:
                return None
            return max(0, self.max_attempts - self._attempts_used
                       - self._nested_attempts_reserved)

    @property
    def nested_attempts_reserved(self) -> int:
        with self._lock:
            return self._nested_attempts_reserved

    @property
    def nested_tokens_reserved(self) -> int:
        with self._lock:
            return self._nested_tokens_reserved

    @property
    def tokens_reserved(self) -> int:
        with self._lock:
            return self._tokens_reserved + self._nested_tokens_reserved

    @property
    def tokens_remaining(self) -> int | None:
        with self._lock:
            if self.max_tokens is None:
                return None
            return max(0, self.max_tokens - self._tokens_used - self._tokens_reserved
                       - self._nested_tokens_reserved)

    @property
    def exhausted_reason(self) -> str:
        with self._lock:
            if (self.max_attempts is not None
                    and self._attempts_used + self._nested_attempts_reserved
                    >= self.max_attempts):
                return "request_attempts"
            if (self.max_tokens is not None
                    and self._tokens_used + self._tokens_reserved
                    + self._nested_tokens_reserved >= self.max_tokens):
                return "model_tokens"
            return self._last_exhausted_reason

    @property
    def exhausted(self) -> bool:
        return bool(self.exhausted_reason)

    @property
    def usage_ratio(self) -> float:
        """请求次数与模型令牌两维占用率的较大者（0..1+），供分级预警只读计算。"""
        with self._lock:
            attempt_ratio = ((self._attempts_used + self._nested_attempts_reserved)
                             / self.max_attempts if self.max_attempts else 0.0)
            token_ratio = ((self._tokens_used + self._tokens_reserved
                            + self._nested_tokens_reserved) / self.max_tokens
                           if self.max_tokens else 0.0)
            return max(attempt_ratio, token_ratio)


def budget_warn_level(occupancy_percent: float,
                      thresholds: tuple = (50, 80, 95)) -> str:
    """D6 成本分级：none/info/warn/limit/hard_stop。纯函数，不改记账。"""
    low, mid, high = thresholds
    if occupancy_percent >= 100:
        return "hard_stop"
    if occupancy_percent >= high:
        return "limit"
    if occupancy_percent >= mid:
        return "warn"
    if occupancy_percent >= low:
        return "info"
    return "none"


class BudgetCheckpointError(ValueError):
    """A saved run cannot safely continue with its configured model budget."""


class CheckpointedRequestBudget:
    """Restore a run budget and persist reservations before provider attempts."""

    ACCOUNTING_VERSION = 1

    def __init__(self, state, path: Path, max_attempts: int | None,
                 max_tokens: int | None) -> None:
        self.state = state
        self.path = Path(path)
        self.error = ""
        self.max_attempts = max_attempts
        self.max_tokens = max_tokens
        if state is None:
            self.request_budget = RequestAttemptBudget(max_attempts, max_tokens)
            return
        self.max_attempts, self.max_tokens = self._restore_limits(
            state, max_attempts, max_tokens)
        initial_tokens = self._restore_counters(state)
        state.runtime = "core"
        state.budget_accounting_version = self.ACCOUNTING_VERSION
        state.budget_max_request_attempts = self.max_attempts
        state.budget_max_model_tokens = self.max_tokens
        state.accounted_model_tokens = initial_tokens
        state.reserved_model_tokens = 0
        self.request_budget = RequestAttemptBudget(
            self.max_attempts, self.max_tokens,
            initial_attempts=state.request_attempts,
            initial_tokens_used=initial_tokens,
            on_reserve=self._persist_reservation,
        )

    def _restore_limits(self, state, max_attempts: int | None,
                        max_tokens: int | None) -> tuple[int, int | None]:
        """Validate the saved accounting version and merge saved limits."""
        has_prior_work = bool(state.turn or state.model_calls or state.request_attempts
                              or state.accounted_model_tokens or state.reserved_model_tokens)
        version = state.budget_accounting_version
        if version not in (0, self.ACCOUNTING_VERSION):
            raise BudgetCheckpointError("unsupported run budget checkpoint version")
        if version == 0 and has_prior_work:
            raise BudgetCheckpointError("prior checkpoint has no reliable budget accounting")
        if version != self.ACCOUNTING_VERSION:
            return max_attempts, max_tokens
        saved_attempt_limit = state.budget_max_request_attempts
        saved_token_limit = state.budget_max_model_tokens
        if (saved_attempt_limit is None or saved_attempt_limit < 0
                or (saved_token_limit is not None and saved_token_limit < 0)):
            raise BudgetCheckpointError("checkpoint is missing its request-attempt budget")
        if (saved_token_limit is None and max_tokens is not None and has_prior_work):
            raise BudgetCheckpointError(
                "checkpoint has no token usage for its earlier model calls")
        restored_attempts = (
            saved_attempt_limit
            if max_attempts is None
            else min(saved_attempt_limit, max_attempts)
        )
        if saved_token_limit is None:
            restored_tokens = max_tokens
        elif max_tokens is None:
            restored_tokens = saved_token_limit
        else:
            restored_tokens = min(saved_token_limit, max_tokens)
        return restored_attempts, restored_tokens

    @staticmethod
    def _restore_counters(state) -> int:
        """Validate saved counters and return the initial accounted-token total."""
        counters = (state.request_attempts, state.accounted_model_tokens,
                    state.reserved_model_tokens)
        if any(type(value) is not int or value < 0 for value in counters):
            raise BudgetCheckpointError("checkpoint contains invalid budget counters")
        return state.accounted_model_tokens + state.reserved_model_tokens

    def _sync_state(self, attempts: int, tokens_used: int,
                    tokens_reserved: int) -> None:
        if self.state is None:
            return
        self.state.budget_accounting_version = self.ACCOUNTING_VERSION
        self.state.budget_max_request_attempts = self.max_attempts
        self.state.budget_max_model_tokens = self.max_tokens
        self.state.request_attempts = attempts
        self.state.accounted_model_tokens = tokens_used
        self.state.reserved_model_tokens = tokens_reserved

    def _write_state(self) -> bool:
        if self.state is None:
            return True
        try:
            self.state.write(self.path)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            return False
        return True

    def _persist_reservation(self, attempts: int, tokens_used: int,
                             tokens_reserved: int) -> bool:
        self._sync_state(attempts, tokens_used, tokens_reserved)
        return self._write_state()

    def checkpoint(self) -> bool:
        budget = self.request_budget
        self._sync_state(budget.attempts_used, budget.tokens_used, budget.tokens_reserved)
        return self._write_state()

    def sync_state(self) -> None:
        budget = self.request_budget
        self._sync_state(budget.attempts_used, budget.tokens_used, budget.tokens_reserved)


_TOKEN_RATIO_MIN = 0.05
_TOKEN_RATIO_MAX = 2.0
_TOKEN_RATIO_SAMPLES = 8
_BYTES_PER_TOKEN_FALLBACK = 3

_ratio_samples: deque[float] = deque(maxlen=_TOKEN_RATIO_SAMPLES)
_ratio_lock = threading.Lock()


def payload_utf8_bytes(messages) -> int:
    """请求体的 UTF-8 字节数，与 estimate 同口径；不含 tools schema。

    前置：``messages`` 可被 json 序列化。易误解点：这个数字是字节量，不是
    token 量；它只用于和 provider 真实用量配对，推导换算比例。
    """
    encoded = json.dumps(messages, ensure_ascii=False, separators=(",", ":"),
                         default=str).encode("utf-8")
    return len(encoded) + 16


def record_provider_tokens(payload_bytes: int, provider_tokens: int) -> bool:
    """用一次 provider 真实回执校准 bytes→token 的换算比例。

    职责：把 (请求体字节, 服务端 prompt_tokens) 换算成样本比例并保留中位数。
    契约：非法或越界样本返回 False 且不入池；正常样本返回 True。
    前置：调用方拿到的 provider_tokens 必须是本轮请求的输入用量，不能是累计值。
    易误解点：这是进程级样本池，同一进程内多个 runtime 共享；比例取中位数是
    为了抗单次异常（如网关把缓存命中算进或漏算）。
    """
    if type(payload_bytes) is not int or payload_bytes <= 0:
        return False
    if type(provider_tokens) is not int or provider_tokens < 0:
        return False
    ratio = provider_tokens / payload_bytes
    if not _TOKEN_RATIO_MIN <= ratio <= _TOKEN_RATIO_MAX:
        return False
    with _ratio_lock:
        _ratio_samples.append(ratio)
    return True


def token_ratio() -> float | None:
    """当前校准比例；样本池为空时返回 None。"""
    with _ratio_lock:
        if not _ratio_samples:
            return None
        return statistics.median(_ratio_samples)


def reset_token_ratio() -> None:
    """清空校准样本；测试用，生产路径不应调用。"""
    with _ratio_lock:
        _ratio_samples.clear()


def estimate_request_tokens(messages, max_output_tokens: int) -> int:
    """Estimate request tokens, preferring the calibrated bytes→token ratio.

    职责：给出本轮请求的输入 token 估算加输出预留。
    契约：有校准样本时按 ``字节 × 中位比例`` 计；无样本时按 ``字节 // 3`` 兜底，
    宁可略高估也不把字节数直接当 token 数（中文材料会被放大约 3 倍）。
    前置：``max_output_tokens`` 为非负整数。
    易误解点：兜底值仍是估算，不是 tokenizer 计数；调用方需自己标注来源。
    """
    if type(max_output_tokens) is not int or max_output_tokens < 0:
        raise ValueError("max_output_tokens must be a non-negative integer")
    payload_bytes = payload_utf8_bytes(messages)
    ratio = token_ratio()
    if ratio is None:
        tokens = max(1, payload_bytes // _BYTES_PER_TOKEN_FALLBACK)
    else:
        tokens = max(1, int(payload_bytes * ratio))
    return tokens + max_output_tokens
