"""Tests for the 4-quadrant KB retrieval benchmark and 4-arm ablation."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from harness.verification.bench import kb_ablation, kb_benchmark  # noqa: E402


class BenchDatasetTests(unittest.TestCase):
    def test_bench_json_schema_and_real_targets(self) -> None:
        cases = kb_benchmark.load_bench(kb_benchmark.DEFAULT_BENCH_PATH)
        self.assertGreaterEqual(len(cases), 20)

        by_quadrant: dict[str, list[dict]] = {q: [] for q in kb_benchmark.QUADRANTS}
        for case in cases:
            by_quadrant[case["quadrant"]].append(case)
        for quadrant, q_cases in by_quadrant.items():
            self.assertGreaterEqual(
                len(q_cases), 5, f"quadrant {quadrant} needs >= 5 cases"
            )

        knowledge_root = REPO_ROOT / "harness" / "knowledge"
        md_paths = [
            p.relative_to(REPO_ROOT).as_posix()
            for p in knowledge_root.rglob("*.md")
        ]
        cwe_data = json.loads(
            (knowledge_root / "taxonomy" / "cwe.json").read_text(encoding="utf-8")
        )
        cwe_ids = set(cwe_data.get("weaknesses", {}))

        for case in cases:
            for pattern in case["expected_any"]:
                if pattern.startswith("CWE-"):
                    self.assertIn(
                        pattern,
                        cwe_ids,
                        f"{case['id']} target {pattern!r} missing from cwe.json",
                    )
                else:
                    matched = any(pattern in rel for rel in md_paths)
                    self.assertTrue(
                        matched,
                        f"{case['id']} target {pattern!r} not found in knowledge/*.md",
                    )

        for case in by_quadrant["anti_leak"]:
            exclude_ids = case.get("exclude_case_ids") or []
            forbidden_ids = case.get("forbidden_case_ids") or []
            self.assertTrue(exclude_ids, f"{case['id']} missing exclude_case_ids")
            self.assertTrue(forbidden_ids, f"{case['id']} missing forbidden_case_ids")
            for cid in forbidden_ids:
                self.assertTrue(
                    (knowledge_root / "ctf_cases" / f"{cid}.md").is_file(),
                    f"forbidden case file missing: {cid}.md",
                )


class BenchMetricsUnitTests(unittest.TestCase):
    def test_evaluate_search_metrics_and_anti_leak_detection(self) -> None:
        cases = [
            {
                "id": "q1",
                "quadrant": "zh_symptom",
                "query": "ssrf",
                "expected_any": ["vulnerabilities/ssrf"],
            },
            {
                "id": "q2",
                "quadrant": "anti_leak",
                "query": "ssrf case",
                "expected_any": ["vulnerabilities/ssrf"],
                "exclude_case_ids": ["CTFARENA-006"],
                "forbidden_case_ids": ["CTFARENA-006"],
            },
        ]

        def _fake_search(case: dict, _limit: int) -> list[dict]:
            if case["id"] == "q1":
                return [
                    {"doc_id": "awd/tooling/ffuf", "path": "knowledge/tooling/ffuf.md"},
                    {"doc_id": "awd/vulnerabilities/ssrf", "path": "knowledge/vulnerabilities/ssrf.md"},
                ]
            return [
                {
                    "doc_id": "solve/ctfarena/CTFARENA-006",
                    "path": "knowledge/ctf_cases/CTFARENA-006.md",
                    "case_id": "CTFARENA-006",
                },
                {"doc_id": "awd/vulnerabilities/ssrf", "path": "knowledge/vulnerabilities/ssrf.md"},
            ]

        report = kb_benchmark.evaluate_search(cases, _fake_search, k=5)
        q1 = report["quadrants"]["zh_symptom"]
        self.assertAlmostEqual(q1["mrr_at_k"], 0.5)
        self.assertAlmostEqual(q1["recall_at_k"], 1.0)
        self.assertGreater(q1["ndcg_at_k"], 0.0)
        self.assertLessEqual(q1["ndcg_at_k"], 1.0)

        al = report["quadrants"]["anti_leak"]
        self.assertEqual(al["anti_leak_violations"], 1)
        self.assertAlmostEqual(al["anti_leak_self_hit_rate"], 1.0)


class AblationMockTests(unittest.TestCase):
    def test_ablation_mock_cli_deterministic_and_fast(self) -> None:
        cmd = [
            sys.executable,
            str(REPO_ROOT / "harness" / "verification" / "bench" / "kb_ablation.py"),
            "--mock",
            "--json",
        ]
        started = time.perf_counter()
        first = subprocess.run(
            cmd, cwd=str(REPO_ROOT), check=True, capture_output=True, text=True
        )
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0)

        second = subprocess.run(
            cmd, cwd=str(REPO_ROOT), check=True, capture_output=True, text=True
        )
        p1 = json.loads(first.stdout)
        p2 = json.loads(second.stdout)

        self.assertEqual(p1["mode"], "mock")
        self.assertEqual(list(p1["arms"]), list(kb_ablation.ARMS))
        for arm in kb_ablation.ARMS:
            self.assertEqual(p1["arms"][arm]["overall"]["mrr_at_k"], p2["arms"][arm]["overall"]["mrr_at_k"])
            self.assertEqual(p1["arms"][arm]["overall"]["recall_at_k"], p2["arms"][arm]["overall"]["recall_at_k"])
            self.assertEqual(
                p1["arms"][arm]["overall"]["anti_leak_violations"],
                p2["arms"][arm]["overall"]["anti_leak_violations"],
            )

        self.assertEqual(p1["arms"]["no_kb"]["overall"]["recall_at_k"], 0.0)
        self.assertGreater(
            p1["arms"]["upgraded_kb"]["quadrants"]["zh_symptom"]["recall_at_k"],
            p1["arms"]["raw_lexical"]["quadrants"]["zh_symptom"]["recall_at_k"],
        )
        self.assertEqual(p1["arms"]["anti_leak_kb"]["overall"]["anti_leak_violations"], 0)
        self.assertEqual(p1["arms"]["anti_leak_kb"]["overall"]["anti_leak_self_hit_rate"], 0.0)
        self.assertGreater(p1["arms"]["anti_leak_kb"]["quadrants"]["anti_leak"]["recall_at_k"], 0.0)


class StandaloneIndexBenchmarkTests(unittest.TestCase):
    def test_standalone_kb_build_and_benchmark_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index_path = kb_benchmark.build_index(Path(tmpdir))
            self.assertTrue(index_path.is_file())

            raw = kb_benchmark.evaluate_index(
                index_path,
                kb_benchmark.DEFAULT_BENCH_PATH,
                k=5,
                lexical_only=True,
                enforce_anti_leak=False,
            )
            upgraded = kb_benchmark.evaluate_index(
                index_path,
                kb_benchmark.DEFAULT_BENCH_PATH,
                k=5,
                lexical_only=False,
                enforce_anti_leak=False,
            )
            anti_leak = kb_benchmark.evaluate_index(
                index_path,
                kb_benchmark.DEFAULT_BENCH_PATH,
                k=5,
                lexical_only=False,
                enforce_anti_leak=True,
            )

            self.assertGreater(
                upgraded["quadrants"]["zh_symptom"]["mrr_at_k"],
                raw["quadrants"]["zh_symptom"]["mrr_at_k"],
            )
            self.assertGreaterEqual(
                upgraded["quadrants"]["zh_symptom"]["recall_at_k"],
                raw["quadrants"]["zh_symptom"]["recall_at_k"],
            )
            self.assertEqual(anti_leak["overall"]["anti_leak_violations"], 0)
            self.assertEqual(anti_leak["overall"]["anti_leak_self_hit_rate"], 0.0)
            self.assertGreater(anti_leak["quadrants"]["anti_leak"]["recall_at_k"], 0.0)

            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "harness" / "verification" / "bench" / "kb_benchmark.py"),
                    "--index",
                    str(index_path),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                check=True,
                capture_output=True,
                text=True,
            )
            cli_payload = json.loads(proc.stdout)
            self.assertEqual(cli_payload["overall"]["anti_leak_violations"], 0)


if __name__ == "__main__":
    unittest.main()
