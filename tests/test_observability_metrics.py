"""Read-only ledger aggregates."""
from __future__ import annotations

import json
import math
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

from agent_runtime.observability.metrics import (
    alerts_enabled, detect_anomalies, emit_anomalies, error_rates, percentile,
    tool_latency,
)


def _ledger(events: list[tuple]) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE events (session_id TEXT, sequence INTEGER, event_id TEXT, "
        "run_id TEXT, turn_id TEXT, kind TEXT, payload_json TEXT, created_at REAL)")
    connection.executemany(
        "INSERT INTO events(session_id, sequence, event_id, run_id, turn_id, kind, "
        "payload_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
        events)
    connection.commit()
    return connection


class LatencyTests(unittest.TestCase):
    def test_percentiles_match_nearest_rank(self):
        durations = list(range(1, 21))
        expected = {
            50: durations[math.ceil(0.50 * 20) - 1],
            95: durations[math.ceil(0.95 * 20) - 1],
            99: durations[math.ceil(0.99 * 20) - 1],
        }
        self.assertEqual(percentile(durations, 50), expected[50])
        self.assertEqual(percentile(durations, 95), expected[95])
        self.assertEqual(percentile(durations, 99), expected[99])
        events = []
        for index, duration in enumerate(durations, start=1):
            payload = json.dumps({"name": "inspect", "duration_seconds": duration,
                                  "status": "completed"})
            events.append(("s", index, f"e{index}", "r", "t1", "tool_completed", payload, index))
        with closing(_ledger(events)) as connection:
            before = connection.total_changes
            stats = tool_latency(connection)
            self.assertEqual(stats["inspect"]["count"], 20)
            self.assertEqual(stats["inspect"]["p50"], expected[50])
            self.assertEqual(stats["inspect"]["p95"], expected[95])
            self.assertEqual(stats["inspect"]["p99"], expected[99])
            self.assertEqual(connection.total_changes, before)

    def test_error_rate_by_kind(self):
        events = []
        for index, category in enumerate(("", "timeout", "invalid", ""), start=1):
            payload = json.dumps({"status": "failed" if category else "completed",
                                  "error_category": category})
            events.append(("s", index, f"e{index}", "r", "t1", "tool_completed", payload, index))
        events.append(("s", 5, "e5", "r", "t1", "run_completed", "{}", 5))
        with closing(_ledger(events)) as connection:
            rates = error_rates(connection)
        self.assertEqual(rates["tool_completed"]["failed"], 2)
        self.assertEqual(rates["tool_completed"]["total"], 4)
        self.assertEqual(rates["tool_completed"]["rate"], 0.5)
        for category in ("timeout", "invalid"):
            self.assertEqual(rates[f"tool_completed:{category}"],
                             {"failed": 1, "total": 4, "rate": 0.25})


class AnomalyDetectionTests(unittest.TestCase):
    def test_threshold_hit_and_miss(self):
        baseline = {"max_tool_calls": 5, "max_tokens": 100, "max_error_rate": 0.2}
        hot = detect_anomalies(
            [{"tool_calls": 20, "tokens": 400, "error_rate": 0.5}], baseline)
        metrics = {item["metric"]: item for item in hot}
        self.assertEqual(metrics["tool_calls"]["value"], 20)
        self.assertEqual(metrics["tool_calls"]["baseline"], 5)
        self.assertEqual(metrics["tokens"]["baseline"], 100)
        calm = detect_anomalies(
            [{"tool_calls": 2, "tokens": 10, "error_rate": 0.0}], baseline)
        self.assertEqual(calm, [])

    def test_emit_is_opt_in(self):
        baseline = {"max_tool_calls": 5, "max_tokens": 100, "max_error_rate": 0.2}
        hot = detect_anomalies(
            [{"tool_calls": 20, "tokens": 10, "error_rate": 0.0}], baseline)
        sink: list[dict] = []
        self.assertEqual(emit_anomalies(hot, sink.append, enabled=False), [])
        self.assertEqual(sink, [])
        sent = emit_anomalies(hot, sink.append, enabled=True)
        self.assertEqual(sent[0]["kind"], "anomaly")
        self.assertEqual(sent[0]["metric"], "tool_calls")
        self.assertEqual(sent[0]["value"], 20)
        self.assertEqual(sent[0]["baseline"], 5)
        calm = detect_anomalies(
            [{"tool_calls": 1, "tokens": 1, "error_rate": 0.0}], baseline)
        before = len(sink)
        emit_anomalies(calm, sink.append, enabled=True)
        self.assertEqual(len(sink), before)
        self.assertFalse(alerts_enabled({}))
        self.assertTrue(alerts_enabled({"OI_ANOMALY_ALERTS": "1"}))
        self.assertFalse(alerts_enabled({"CHAMPION_ANOMALY_ALERTS": "1"}))
        self.assertTrue(alerts_enabled({"CUSTOM_ALERTS": "yes"}, env_key="CUSTOM_ALERTS"))
        source = Path("harness/src/oi_core/observability/metrics.py").read_text(encoding="utf-8")
        for verb in ("INSERT", "UPDATE", "DELETE"):
            self.assertNotIn(verb, source)
        loop = Path("harness/src/oi_core/engine/loop.py").read_text(encoding="utf-8")
        self.assertNotIn("observability.metrics", loop)
        self.assertNotIn("metrics.py", loop)


if __name__ == "__main__":
    unittest.main()
