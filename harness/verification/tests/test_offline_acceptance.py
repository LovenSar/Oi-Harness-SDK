from __future__ import annotations

import io
import json
import sqlite3
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from harness.tools.offline_acceptance.__main__ import main
from harness.tools.offline_acceptance.integrity_checks import receipt_checks, state_checks
from harness.tools.offline_acceptance.report import full_report
from harness.tools.offline_acceptance.runtime_checks import harness_checks, tool_checks


class RuntimeAcceptanceTests(unittest.TestCase):
    def test_stops_and_category_rates_have_evidence(self):
        report = harness_checks()
        self.assertEqual(report["passed"], 1)
        self.assertEqual([row["actual"] for row in report["stop_cases"]],
                         ["cancelled", "deadline_exceeded", "protocol_error"])
        self.assertTrue(all(row["event"]["sequence"] > 0 for row in report["stop_cases"]))
        self.assertEqual(report["error_rates"]["tool_completed:deadline"]["rate"], 0.25)

    def test_unauthorized_calls_stay_inert_and_unknown_write_stops(self):
        report = tool_checks()
        self.assertEqual(report["passed"], 1)
        rows = {row["case"]: row for row in report["cases"]}
        for name in ("invalid_arguments", "denied", "unapproved", "expired", "mixed_batch", "read_only"):
            self.assertEqual((rows[name]["hook_calls"], rows[name]["executions"]), (0, 0))
        self.assertEqual(rows["unknown_outcome"]["actual"], "needs_reconciliation")
        self.assertEqual(rows["unknown_outcome"]["model_calls"], 1)
        self.assertEqual(rows["duplicate_request"]["executions"], 1)
        self.assertEqual((rows["revocation_before_sibling"]["hook_calls"],
                          rows["revocation_before_sibling"]["executions"]), (1, 0))

    def test_receipt_verification_and_resume_preserve_trusted_evidence(self):
        receipts, state = receipt_checks(), state_checks()
        self.assertEqual((receipts["passed"], receipts["confirmations"]), (1, 1))
        self.assertEqual(state["passed"], 1)
        self.assertEqual(state["compaction"]["rounds"], 2)
        self.assertEqual(state["compaction"]["folded_evidence_and_constraint"], 1)
        self.assertGreater(state["restored_messages"], 0)
        self.assertEqual(state["continuous"], state["resumed"])
        self.assertIsNotNone(state["review"]["cross_session"])
        self.assertIsNotNone(state["review"]["corrupt_checkpoint"])

    def test_report_keeps_multi_agent_grade_zero_without_a_measured_benefit(self):
        measurements = {"blue_serial": {"p50_ms": 10, "p95_ms": 20},
                        "blue_partitioned": {"p50_ms": 12, "p95_ms": 22}}
        no_benefit = {"children": 4, "child_delay_ms": 50.0,
                      "serial": {"p50_ms": 200, "p95_ms": 200},
                      "parallel": {"p50_ms": 200, "p95_ms": 200},
                      "speedup": 1.0, "passed": 0}
        with (patch("harness.tools.offline_acceptance.report.benchmark", return_value=measurements),
              patch("harness.tools.offline_acceptance.report.cooperation_report",
                    return_value=no_benefit)):
            report = full_report(5)
        self.assertEqual(report["p0_passed"], 1)
        self.assertEqual(report["failing_grades"], ["multi_agent"])
        self.assertEqual(len(report["grades"]), 8)
        self.assertEqual(report["cooperation"]["identical_reports"], 1)
        self.assertEqual(report["passed"], 0)
        self.assertEqual(report["external_checks"]["operating_system_isolation"], 0)

    def test_multi_agent_grade_follows_the_measured_dispatch_speedup(self):
        """The grade reports the real dispatch path, not a fixture proxy.

        The partitioned blue replay cannot produce a faster median or a
        higher coverage: partitioning one snapshot by source yields the same
        report, and threading a pure-Python grouping step is slower than the
        serial path. The grade therefore measures the sub-agent dispatcher.
        """
        for speedup, expected in ((0.5, 0), (1.0, 0), (2.0, 1)):
            with self.subTest(speedup=speedup):
                measured = {"children": 4, "child_delay_ms": 50.0,
                            "serial": {"p50_ms": 200, "p95_ms": 200},
                            "parallel": {"p50_ms": 100, "p95_ms": 100},
                            "speedup": speedup, "passed": int(speedup > 1.0)}
                with patch("harness.tools.offline_acceptance.report.cooperation_report",
                           return_value=measured):
                    report = full_report(5)
                self.assertEqual(report["grades"]["multi_agent"], expected)
                self.assertEqual(report["cooperation"]["dispatch"]["speedup"], speedup)

    def test_missing_sqlite_features_produce_a_partial_report_and_nonzero_exit(self):
        error = sqlite3.OperationalError("fixture SQLite feature unavailable")
        with (patch("harness.tools.offline_acceptance.report.manual_report", side_effect=error),
              patch("harness.tools.offline_acceptance.report.benchmark", return_value={})):
            report = full_report(5)
        self.assertEqual(report["grades"]["rag"], 0)
        self.assertEqual(report["grades"]["harness"], 1)
        self.assertEqual(report["blue"]["passed"], 1)
        self.assertEqual(report["manuals"]["error"]["kind"], "OperationalError")
        output = io.StringIO()
        with (patch("sys.argv", ["offline_acceptance", "--manuals"]),
              patch("harness.tools.offline_acceptance.__main__.manual_report", side_effect=error),
              redirect_stdout(output)):
            self.assertEqual(main(), 1)
        self.assertEqual(json.loads(output.getvalue())["passed"], 0)
