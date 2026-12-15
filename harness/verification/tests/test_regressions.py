"""Regression cases for persisted state, evidence integrity and actual wire formats."""
import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.ctf.cortex import Cortex, _clip
from oi_core.storage.atomic import atomic_json, valid_id
from test_cortex import META
from test_champion_agent import setup_env, agent


class EvidenceRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cx = Cortex(str(self.root / "graph.db"))
        self.iid = self.cx.open_intent("C1", 0, 50, "v")
        self.cx.claim(self.iid)

    def tearDown(self):
        self.cx.close()
        self.tmp.cleanup()

    def run_artifacts(self, solved=True):
        atomic_json(self.root / "result.json", {"solved": ["flag"] if solved else [],
                    "answers": {"flag": "FLAG{real}"} if solved else {}, "tool_calls_made": 3})
        atomic_json(self.root / "blackboard.json", {"trials": {"jwt": {
            "n": 3, "reward": 1, "assigned": "uct", "worked": "verified"}}})

    def test_agent_mapping_harvest_and_replay_are_idempotent(self):
        self.run_artifacts()
        first = self.cx.harvest(str(self.root), "C1", META, self.iid)
        version = self.cx.knowledge_version("C1", META)
        second = self.cx.harvest(str(self.root), "C1", META, self.iid)
        self.assertEqual(first, second)
        self.assertEqual(version, self.cx.knowledge_version("C1", META))
        self.assertEqual(self.cx.lessons()[0]["sample_count"], 1)

    def test_fake_flag_signal_without_platform_answer_does_not_create_lesson(self):
        self.run_artifacts(False)
        self.cx.harvest(str(self.root), "C1", META, self.iid)
        self.assertEqual(self.cx.lessons(), [])

    def test_solved_ids_without_answers_are_not_success(self):
        atomic_json(self.root / "result.json", {"solved": ["flag"], "answers": {}})
        result = self.cx.harvest(str(self.root), "C1", META, self.iid)
        self.assertFalse(result["solved"])

    def test_missing_result_is_retryable_infrastructure_failure(self):
        result = self.cx.harvest(str(self.root), "C1", META, self.iid)
        self.assertTrue(result["infra_failure"])
        self.assertTrue(self.cx.retry_legal("C1", META)[0])

    def test_corrupt_result_does_not_commit_knowledge(self):
        (self.root / "result.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.cx.harvest(str(self.root), "C1", META, self.iid)
        self.assertEqual(self.cx.intent(self.iid)["state"], "claimed")

    def test_same_evidence_does_not_inflate_samples(self):
        lid = self.cx.upsert_lesson("jwt", "working", "harvested", "C1", "uct")
        self.cx.upsert_lesson("jwt", "working", "harvested", "C1", "uct")
        self.cx.upsert_lesson("jwt", "working", "harvested", "C2", "uct")
        self.assertEqual(self.cx.lesson(lid)["sample_count"], 2)

    def test_poison_and_revise_are_legal_and_change_version(self):
        lid = self.cx.upsert_lesson("jwt", "old", "curated")
        version = self.cx.knowledge_version("C1", META)
        self.cx.poison_lesson(lid)
        self.assertNotEqual(version, self.cx.knowledge_version("C1", META))
        new = self.cx.revise_lesson(lid, "new")
        self.assertNotEqual(lid, new)
        self.assertEqual(self.cx.revise_lesson(new, "new"), new)
        self.assertEqual(self.cx.lesson(new)["pheromone_base"], 0.8)

    def test_operational_secret_is_removed_from_graph_and_audit(self):
        with patch.dict(os.environ, {"CTFY_TOKEN": "secret-platform-token-for-regression"}):
            self.cx.add_fact("C1", "credential", {"value": os.environ["CTFY_TOKEN"]}, "tool")
            self.cx.audit("tool", "error", os.environ["CTFY_TOKEN"])
            dump = "\n".join(self.cx.conn.iterdump())
        self.assertNotIn("secret-platform-token-for-regression", dump)

    def test_wal_enabled(self):
        self.assertEqual(self.cx.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_projection_handles_large_protected_records(self):
        out = _clip({"failed": [{"approaches": ["中" * 6000]}], "techniques": [{"worked": "a" * 6000}],
                     "services": [], "credentials": [], "solved": []}, 300)
        self.assertLessEqual(len(json.dumps(out, ensure_ascii=False)), 300)
        self.assertTrue(out["failed"])
        self.assertTrue(out["techniques"])


class AgentRegressions(unittest.TestCase):
    def setUp(self):
        self.root = setup_env(self)

    def tearDown(self):
        agent.WORK_DIR = self.old_work
        agent.RESULT_PATH = self.old_work / "result.json"
        agent.BLACKBOARD = self.old_work / "blackboard.json"
        agent._tool_history.clear()
        self.tmp.cleanup()

    def test_read_file_resolves_relative_to_work_directory(self):
        self.assertIn("FLAG{uct_wins_2026}", agent.read_file("attachments/flag.txt"))

    def test_partial_rewards_do_not_become_success(self):
        bb = agent.load_bb()
        agent.record_trial(bb, "jwt", "uct", 0.5)
        agent.record_trial(bb, "jwt", "uct", 0.5)
        self.assertEqual(bb["trials"]["jwt"]["reward"], 0.5)

    def test_uct_matches_logarithmic_exploration(self):
        from agent_runtime.domains.ctf_strategy import uct_score
        exploration = agent.DEFAULT_EXPLORATION or 1.4
        self.assertAlmostEqual(uct_score({"n": 4, "conf": 0.2}, 10),
                               0.2 + exploration * math.sqrt(math.log(10) / 4))
        self.assertEqual(agent.pick_technique({}, [], 0), (None, "model"))

    def test_ids_reject_directory_components(self):
        for value in [".", "..", "a\n", "", "a/../b", "a."]:
            self.assertFalse(valid_id(value), value)
