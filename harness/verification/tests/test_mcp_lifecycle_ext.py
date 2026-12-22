"""Extension evidence for the MCP five-state lifecycle.

Covers observability snapshots, transition robustness, backoff boundaries,
deterministic thread-safety, and the full ``classify_error`` matrix. The older
``test_mcp_lifecycle.py`` staying green is not proof of these behaviours.
"""
from __future__ import annotations

import dataclasses
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from oi_core.extensions.mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionState,
    ConnectionUnavailable,
    LifecycleSnapshot,
    classify_error,
)


def make_life(*, max_attempts: int = 3, cap_seconds: float = 30.0,
              delays: list[float] | None = None) -> ConnectionLifecycle:
    recorded: list[float] = delays if delays is not None else []
    return ConnectionLifecycle(
        max_attempts=max_attempts, cap_seconds=cap_seconds,
        clock=lambda: 0.0, sleeper=lambda delay: recorded.append(delay))


def assert_no_lift_after_disabled(history: list[ConnectionState]) -> None:
    seen_disabled = False
    for state in history:
        if state is ConnectionState.DISABLED:
            seen_disabled = True
        elif seen_disabled:
            raise AssertionError(f"illegal lift after DISABLED: {state}")


class SnapshotTests(unittest.TestCase):
    def test_initial_snapshot_values(self):
        life = make_life()
        snap = life.snapshot()
        self.assertIsInstance(snap, LifecycleSnapshot)
        self.assertEqual(snap.state, ConnectionState.PENDING)
        self.assertEqual(snap.attempts, 0)
        self.assertEqual(snap.max_attempts, 3)
        self.assertEqual(snap.cap_seconds, 30.0)
        self.assertEqual(snap.delays, ())
        self.assertEqual(snap.history, (ConnectionState.PENDING,))
        self.assertIsNone(snap.last_error_kind)
        self.assertEqual(snap.last_error_message, "")
        self.assertEqual(snap.next_retry_delay, 1.0)
        self.assertTrue(snap.retryable)
        self.assertTrue(snap.available)

    def test_snapshot_is_frozen_and_typed(self):
        life = make_life()
        life.observe(TimeoutError("timed out"))
        snap = life.snapshot()
        self.assertIsInstance(snap.delays, tuple)
        self.assertIsInstance(snap.history, tuple)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            snap.state = ConnectionState.DISABLED  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            snap.delays = ()  # type: ignore[misc]

    def test_snapshot_is_independent_of_later_mutation(self):
        life = make_life()
        first = life.snapshot()
        life.observe(TimeoutError("timed out"))
        life.observe(TimeoutError("timed out"))
        second = life.snapshot()
        # The earlier snapshot must not absorb later transitions.
        self.assertEqual(first.attempts, 0)
        self.assertEqual(first.delays, ())
        self.assertEqual(first.history, (ConnectionState.PENDING,))
        self.assertEqual(second.attempts, 2)
        self.assertEqual(len(second.delays), 2)
        self.assertEqual(len(second.history), len(life.history))

    def test_last_error_message_is_bounded(self):
        long_message = "x" * 400
        life = make_life()
        life.observe(TimeoutError(long_message))
        snap = life.snapshot()
        self.assertEqual(snap.last_error_kind, "transient")
        self.assertEqual(len(snap.last_error_message), 300)
        self.assertEqual(snap.last_error_message, long_message[:300])

    def test_snapshot_flags_per_state(self):
        life = make_life()

        life.mark_connected()
        snap = life.snapshot()
        self.assertTrue(snap.available)
        self.assertTrue(snap.retryable)

        life.observe(Exception("unauthorized token"))
        snap = life.snapshot()
        self.assertEqual(snap.state, ConnectionState.NEEDS_AUTH)
        self.assertTrue(snap.available)
        self.assertFalse(snap.retryable)
        self.assertIsNone(snap.next_retry_delay)

        life.enable()
        life.observe(FileNotFoundError("missing binary"))
        snap = life.snapshot()
        self.assertEqual(snap.state, ConnectionState.FAILED)
        self.assertTrue(snap.available)
        self.assertFalse(snap.retryable)

        life.enable()
        with self.assertRaises(TimeoutError):
            life.run_idempotent(lambda: (_ for _ in ()).throw(
                TimeoutError("timed out")))
        snap = life.snapshot()
        self.assertEqual(snap.state, ConnectionState.DISABLED)
        self.assertFalse(snap.available)
        self.assertFalse(snap.retryable)
        self.assertIsNone(snap.next_retry_delay)

    def test_public_members_are_preserved(self):
        life = make_life()
        for name in ("state", "history", "attempts", "delays", "max_attempts",
                     "cap_seconds"):
            self.assertTrue(hasattr(life, name), name)
        for name in ("mark_connected", "disable", "enable", "observe",
                     "run_idempotent", "invoke_once"):
            self.assertTrue(callable(getattr(life, name)), name)


class TransitionRobustnessTests(unittest.TestCase):
    def test_classify_non_exception_is_application(self):
        for dirty in (None, "not an exception", 123, [1, 2]):
            self.assertEqual(classify_error(dirty), "application", repr(dirty))

    def test_classify_empty_message_is_application(self):
        self.assertEqual(classify_error(Exception("")), "application")
        self.assertEqual(classify_error(Exception("   ")), "application")

    def test_observe_non_exception_raises_type_error(self):
        life = make_life()
        with self.assertRaises(TypeError):
            life.observe(None)
        with self.assertRaises(TypeError):
            life.observe("boom")
        # State must stay untouched after the rejected observation.
        self.assertEqual(life.state, ConnectionState.PENDING)
        self.assertEqual(life.attempts, 0)

    def test_disabled_never_lifts_to_active_state(self):
        life = make_life()
        life.disable()
        life.observe(TimeoutError("timed out"))
        self.assertEqual(life.state, ConnectionState.DISABLED)
        life.observe(Exception("unauthorized"))
        self.assertEqual(life.state, ConnectionState.DISABLED)
        life.observe(FileNotFoundError("missing"))
        self.assertEqual(life.state, ConnectionState.DISABLED)
        life.observe(Exception("generic boom"))
        self.assertEqual(life.state, ConnectionState.DISABLED)

    def test_mark_connected_keeps_history(self):
        life = make_life()
        life.observe(FileNotFoundError("missing binary"))
        history_before = list(life.history)
        life.mark_connected()
        self.assertEqual(life.attempts, 0)
        self.assertEqual(life.history[:len(history_before)], history_before)
        self.assertEqual(life.history[-1], ConnectionState.CONNECTED)

    def test_enable_clears_last_error_record(self):
        life = make_life()
        life.observe(Exception("unauthorized token"))
        self.assertEqual(life.snapshot().last_error_kind, "auth")
        life.enable()
        snap = life.snapshot()
        self.assertIsNone(snap.last_error_kind)
        self.assertEqual(snap.last_error_message, "")
        self.assertEqual(snap.state, ConnectionState.PENDING)
        self.assertEqual(snap.attempts, 0)

    def test_disable_is_idempotent(self):
        life = make_life()
        life.disable()
        history_once = list(life.history)
        life.disable()
        self.assertEqual(life.history, history_once)
        self.assertEqual(life.state, ConnectionState.DISABLED)
        self.assertEqual(life.history.count(ConnectionState.DISABLED), 1)

    def test_reset_restores_fresh_instance(self):
        life = make_life(max_attempts=2)
        life.observe(TimeoutError("timed out"))
        life.observe(FileNotFoundError("missing"))
        life.disable()
        life.reset()
        self.assertEqual(life.state, ConnectionState.PENDING)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(life.delays, [])
        self.assertEqual(life.history, [ConnectionState.PENDING])
        snap = life.snapshot()
        self.assertIsNone(snap.last_error_kind)
        self.assertEqual(snap.last_error_message, "")

    def test_history_trace_is_complete_and_replayable(self):
        life = make_life()
        life.mark_connected()
        life.observe(Exception("unauthorized"))
        life.enable()
        life.observe(FileNotFoundError("missing"))
        life.enable()
        with self.assertRaises(TimeoutError):
            life.run_idempotent(lambda: (_ for _ in ()).throw(
                TimeoutError("timed out")))

        snap = life.snapshot()
        self.assertEqual(list(snap.history), life.history)
        # Replay the recorded trace step by step: every recorded transition
        # must be a valid state, and the trace must contain all five states.
        replay = list(snap.history)
        for expected in replay:
            self.assertIn(expected, ConnectionState)
        expected_states = {
            ConnectionState.CONNECTED, ConnectionState.NEEDS_AUTH,
            ConnectionState.FAILED, ConnectionState.DISABLED,
            ConnectionState.PENDING,
        }
        self.assertEqual(set(replay), expected_states)
        assert_no_lift_after_disabled(replay)


class BackoffBoundaryTests(unittest.TestCase):
    def test_max_attempts_zero_disables_immediately(self):
        delays: list[float] = []
        life = ConnectionLifecycle(
            max_attempts=0, cap_seconds=30,
            clock=lambda: 0.0, sleeper=lambda d: delays.append(d))
        action = life.observe(TimeoutError("timed out"))
        self.assertEqual(action, "stop")
        self.assertEqual(life.state, ConnectionState.DISABLED)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(delays, [])

    def test_cap_below_one_clamps_every_delay(self):
        life = make_life(max_attempts=3, cap_seconds=0.25)
        for _ in range(3):
            life.observe(TimeoutError("timed out"))
        self.assertEqual(life.delays, [0.25, 0.25, 0.25])
        self.assertEqual(life.attempts, 3)
        self.assertEqual(life.state, ConnectionState.DISABLED)

    def test_sleeper_failure_keeps_state_consistent(self):
        def bad_sleeper(_delay: float) -> None:
            raise RuntimeError("clock backend down")

        life = ConnectionLifecycle(
            max_attempts=3, cap_seconds=1.0,
            clock=lambda: 0.0, sleeper=bad_sleeper)
        with self.assertRaises(RuntimeError):
            life.observe(TimeoutError("timed out"))
        # Accounting and state were committed inside the lock before sleep;
        # the sleep failure must not roll them back or flip the state.
        self.assertEqual(life.state, ConnectionState.PENDING)
        self.assertEqual(life.attempts, 1)
        self.assertEqual(life.delays, [1.0])

    def test_recover_after_exhaustion_via_enable(self):
        life = make_life(max_attempts=2)
        with self.assertRaises(TimeoutError):
            life.run_idempotent(lambda: (_ for _ in ()).throw(
                TimeoutError("timed out")))
        self.assertEqual(life.state, ConnectionState.DISABLED)
        life.enable()
        result = life.run_idempotent(lambda: "ok")
        self.assertEqual(result, "ok")
        self.assertEqual(life.state, ConnectionState.CONNECTED)
        self.assertEqual(life.attempts, 0)

    def test_auth_and_fatal_do_not_count_or_sleep(self):
        delays: list[float] = []
        life = ConnectionLifecycle(
            max_attempts=3, cap_seconds=30,
            clock=lambda: 0.0, sleeper=lambda d: delays.append(d))
        life.observe(Exception("HTTP 401 invalid token"))
        self.assertEqual(life.state, ConnectionState.NEEDS_AUTH)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(delays, [])
        life.observe(FileNotFoundError("command not found"))
        self.assertEqual(life.state, ConnectionState.FAILED)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(delays, [])


class ConcurrencyTests(unittest.TestCase):
    THREADS = 16

    def _run_workers(self, worker) -> list[BaseException]:
        barrier = threading.Barrier(self.THREADS)
        outcomes: list[BaseException] = []
        guard = threading.Lock()

        def wrapped() -> None:
            barrier.wait()
            try:
                worker()
            except BaseException as exc:  # collected for the assertion below
                with guard:
                    outcomes.append(exc)

        threads = [threading.Thread(target=wrapped) for _ in range(self.THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return outcomes

    def test_concurrent_observe_keeps_attempts_bounded(self):
        life = make_life(max_attempts=3, cap_seconds=1.0)
        self._run_workers(lambda: life.observe(TimeoutError("timed out")))
        self.assertLessEqual(life.attempts, life.max_attempts)
        self.assertIn(life.state, (ConnectionState.PENDING,
                                   ConnectionState.DISABLED))
        self.assertEqual(len(life.delays), life.attempts)
        assert_no_lift_after_disabled(life.history)

    def test_concurrent_idempotent_runs_are_consistent(self):
        life = make_life(max_attempts=3, cap_seconds=1.0)

        def flaky() -> None:
            raise TimeoutError("timed out")

        self._run_workers(lambda: life.run_idempotent(flaky))
        self.assertLessEqual(life.attempts, life.max_attempts)
        self.assertIn(life.state, (ConnectionState.PENDING,
                                   ConnectionState.DISABLED))
        self.assertEqual(len(life.delays), life.attempts)
        assert_no_lift_after_disabled(life.history)

    def test_disabled_gate_raises_under_concurrency(self):
        life = make_life(max_attempts=3, cap_seconds=1.0)
        life.disable()
        outcomes = self._run_workers(
            lambda: life.invoke_once(lambda: "never called"))
        self.assertTrue(outcomes)
        for exc in outcomes:
            self.assertIsInstance(exc, ConnectionUnavailable)
        self.assertEqual(life.state, ConnectionState.DISABLED)


class ClassifyMatrixTests(unittest.TestCase):
    def test_error_kind_matrix(self):
        cases = [
            # (exc, expected kind)
            (type("E", (Exception,), {"code": 401})("unauthorized"), "auth"),
            (type("E", (Exception,), {"code": 403})("forbidden"), "auth"),
            (type("E", (Exception,), {"http_status": 404})("gone"), "transient"),
            (type("E", (Exception,), {"http_status": 410})("expired"), "transient"),
            (type("E", (Exception,), {"session_invalid": True})("session"), "transient"),
            (TimeoutError("request timed out"), "transient"),
            (ConnectionResetError("connection reset by peer"), "transient"),
            (ConnectionRefusedError("connection refused"), "transient"),
            (FileNotFoundError("command not found"), "fatal"),
            (Exception("protocol version mismatch"), "fatal"),
            (Exception("incompatible client version"), "fatal"),
            (Exception("could not start server"), "fatal"),
            (Exception("config error in manifest"), "fatal"),
            (Exception("凭证已过期，请重新登录"), "auth"),
            (Exception("认证失败"), "auth"),
            (Exception("something exploded unexpectedly"), "application"),
            (Exception(""), "application"),
        ]
        for exc, expected in cases:
            with self.subTest(exc=repr(exc)):
                self.assertEqual(classify_error(exc), expected)

    def test_classify_dirty_inputs_do_not_raise(self):
        for dirty in (None, "", 0, object(), [], {}):
            with self.subTest(dirty=repr(dirty)):
                self.assertEqual(classify_error(dirty), "application")


if __name__ == "__main__":
    unittest.main()
