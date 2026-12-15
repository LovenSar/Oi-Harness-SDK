"""binshao/cortex 属性测试 —— DESIGN_fusion.md §10 全集。

A1 append-only 强制        A2 置换链不变量       A3 收割幂等
A4 投影预算+死知识         A5 ΔK 拒绝            A6 无秘密泄漏
H1 凭据投毒止步            H2 冲突→anomaly       H3 单样本封顶
F1 收割中途崩→回滚→幂等    F2 (网关层测试，见 gateway)  U1 UCT 顺序 D1 投影确定性
"""
from __future__ import annotations
import json
import random
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from adapters.ctf.cortex import Cortex, _etld1, _clip           # noqa: E402
from adapters.ctf.vocabulary import normalize                    # noqa: E402

META = {"category": "web", "tags": ["jwt", "xss"], "description": "auth bypass with jwt tokens",
        "questions": [{"id": "flag"}]}
META2 = {"category": "cloud", "tags": ["k8s"], "description": "pod escape"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cx = Cortex(str(Path(self.tmp.name) / "cortex.db"))
        self.run_dir = Path(self.tmp.name) / "run"
        self.run_dir.mkdir()

    def tearDown(self):
        self.cx.close()
        self.tmp.cleanup()

    def _make_run(self, solved=False, extra_bb=None):
        result = {"solved": ["flag"] if solved else [],
                  "answers": {"flag": "FLAG{x}"} if solved else {},
                  "stop_reason": "done" if solved else "max_turns",
                  "tool_calls_made": 7}
        bb = {"findings": [{"type": "port", "host": "chall-01.ctf.internal", "port": "80",
                            "service": "http"}],
              "credentials": [{"value": "admin:pw123"}],
              "failed_paths": [{"challenge": "C1", "approaches": "nmap+curl"}],
              "hints": [{"type": "flag_candidate", "value": "FLAG{found_in_tool}"}],
              "trials": [{"technique": "jwt-alg-confusion", "assigned": "uct",
                          "n": 2, "reward": 1, "worked": "alg=none + weak secret"}]}
        bb.update(extra_bb or {})
        (self.run_dir / "result.json").write_text(json.dumps(result))
        (self.run_dir / "blackboard.json").write_text(json.dumps(bb))
        return result, bb


class InvariantTests(Base):
    def test_unknown_question_manifest_preserves_partial_without_claiming_completion(self):
        iid = self.cx.open_intent("C1", 0, 50, "v0")
        self.cx.claim(iid)
        self._make_run(solved=True)
        summary = self.cx.harvest(str(self.run_dir), "C1", {**META, "questions": []}, iid)
        self.assertFalse(summary["solved"])
        self.assertTrue(summary["partial_solved"])
        self.assertEqual(self.cx.solved_challenges(None), [])
        self.assertTrue(self.cx.facts("C1", "flag_submitted"))
        self.assertTrue(self.cx.retry_legal("C1", META)[0])

    def test_A1_append_only_enforced(self):
        fid = self.cx.add_fact("C1", "service_found", {"host": "h", "port": "80"}, "tool")
        with self.assertRaises(sqlite3.IntegrityError):
            self.cx.conn.execute("UPDATE cortex_fact SET data='{}' WHERE id=?", (fid,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.cx.conn.execute("DELETE FROM cortex_fact WHERE id=?", (fid,))

    def test_A1b_random_ops_never_mutate(self):
        rng = random.Random(42)
        for _ in range(200):
            i = rng.choice(["fact", "fact", "lesson", "intent"])
            if i == "fact":
                self.cx.add_fact("C1", "service_found", {"n": rng.randint(0, 99)}, "tool")
            elif i == "lesson":
                self.cx.upsert_lesson("jwt", f"w{rng.randint(0, 20)}", "harvested", "C1", "uct")
            else:
                iid = self.cx.open_intent("C1", 0, 50, "v")
                if rng.random() < 0.5:
                    self.cx.claim(iid)
        n = self.cx.conn.execute("SELECT COUNT(*) c FROM cortex_fact").fetchone()["c"]
        self.assertGreater(n, 0)   # 全程无 ABORT 逃逸（出现即抛错失败）

    def test_A2_chain_invariants(self):
        rng = random.Random(7)
        prev = None
        for _ in range(50):
            new = self.cx.add_fact("C1", "failed_approach",
                                   {"approaches": [f"a{rng.randint(0, 5)}"]}, "tool",
                                   supersedes=prev)
            if new:
                prev = new
        rows = self.cx.facts("C1", "failed_approach")
        superseded = {r["supersedes"] for r in rows if r["supersedes"]}
        heads = [r for r in rows if r["id"] not in superseded]
        self.assertEqual(len(heads), 1)                       # 链头唯一
        ids = [r["id"] for r in rows]
        for r in rows:
            if r["supersedes"]:
                self.assertIn(r["supersedes"], ids)
                self.assertLess(r["supersedes"], r["id"])     # 无环（单调）

    def test_A3_harvest_idempotent(self):
        iid = self.cx.open_intent("C1", 0, 50, "v0")
        self.cx.claim(iid)
        self._make_run(solved=True)
        self.cx.harvest(str(self.run_dir), "C1", META, iid)
        n1 = self.cx.conn.execute("SELECT COUNT(*) c FROM cortex_fact").fetchone()["c"]
        # 意图已 done；重跑收割（换新意图场景不可能，但幂等必须成立）
        self.cx.harvest(str(self.run_dir), "C1", META, iid)
        n2 = self.cx.conn.execute("SELECT COUNT(*) c FROM cortex_fact").fetchone()["c"]
        self.assertEqual(n1, n2)
        self.assertGreater(self.cx.metrics["harvest_dedup"], 0)

    def test_A4_projection_budget_and_dead_knowledge(self):
        # 活 lesson + 死 lesson（过期）
        self.cx.upsert_lesson("jwt", "alg=none", "harvested", "C0", "uct")
        dead = {"pattern": "xss", "worked": "old", "source": "harvested",
                "assignment_mechanism": "uct", "pheromone_base": 0.7,
                "half_life_h": 1, "sample_count": 1, "created_at": time.time() - 240 * 3600}
        self.cx.conn.execute(
            "INSERT INTO cortex_lesson(pattern,worked,source,challenge_id,"
            "assignment_mechanism,pheromone_base,half_life_h,sample_count,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)", (dead["pattern"], dead["worked"], dead["source"],
                                          None, dead["assignment_mechanism"],
                                          dead["pheromone_base"], dead["half_life_h"],
                                          dead["sample_count"], dead["created_at"]))
        for i in range(30):          # 塞满预算逼裁剪
            self.cx.add_fact("C1", "service_found", {"host": f"h{i}.x", "port": "80"}, "tool")
        seed = self.cx.project("C1", META)
        self.assertLessEqual(len(json.dumps(seed, ensure_ascii=False)), 1500)
        pats = [t["pattern"] for t in seed["techniques"]]
        self.assertIn("authentication-jwt", pats)   # R2 归一后 canonical 名
        self.assertNotIn("xss", pats)               # 死 lesson（ph≈0）绝不出现

    def test_A5_deltaK_reject(self):
        iid = self.cx.open_intent("C1", 0, 50, "v0")
        self.cx.claim(iid)
        self._make_run(solved=False)
        self.cx.harvest(str(self.run_dir), "C1", META, iid)
        legal, why = self.cx.retry_legal("C1", META)
        self.assertFalse(legal)
        self.assertEqual(why, "knowledge_unchanged")
        # 新知识到达 → 合法
        self.cx.upsert_lesson("xss", "svg payload", "curated", None, "model")
        legal, why = self.cx.retry_legal("C1", META)
        self.assertTrue(legal)

    def test_A6_no_secret_leak(self):
        self._make_run(solved=True, extra_bb={"credentials": [{"value": "sk-abc123def456ghi789"}]})
        iid = self.cx.open_intent("C1", 0, 50, "v0")
        self.cx.claim(iid)
        self.cx.harvest(str(self.run_dir), "C1", META, iid)
        blob = "\n".join(json.dumps(dict(r)) for q in
                         ("SELECT * FROM cortex_fact", "SELECT * FROM cortex_lesson")
                         for r in self.cx.conn.execute(q))
        self.assertIsNone(re.search(r"sk-[a-zA-Z0-9]{20,}|Bearer [A-Za-z0-9]", blob),
                          "凭据泄漏进图（S1 违规）")

    def test_H1_poison_credential_stops_at_scope(self):
        iid = self.cx.open_intent("C1", 0, 50, "v0")
        self.cx.claim(iid)
        self._make_run(solved=True)
        self.cx.harvest(str(self.run_dir), "C1", META, iid)
        # C1 的黑板凭据默认 scope=challenge；C2 投影（同 web 类）不得出现该凭据
        seed = self.cx.project("C2", META)
        values = [c.get("value") for c in seed["credentials"]]
        self.assertNotIn("admin:pw123", values)

    def test_H2_conflict_anomaly(self):
        iid = self.cx.open_intent("C1", 0, 50, "v0")
        self.cx.claim(iid)
        result, bb = self._make_run(solved=False)   # 工具声称找到 flag，平台无 correct
        self.cx.harvest(str(self.run_dir), "C1", META, iid)
        anomalies = self.cx.facts("C1", "anomaly")
        self.assertEqual(len(anomalies), 1)
        self.assertIn("tool_flag_unconfirmed", anomalies[0]["data"]["conflict"])

    def test_H3_single_sample_cap_semantics(self):
        # curated 与 harvested 二证才能 sample+1：同源重复 upsert 不加样
        lid = self.cx.upsert_lesson("jwt", "same worked", "curated", None, "model")
        self.cx.upsert_lesson("jwt", "same worked", "curated", None, "model")
        self.assertEqual(self.cx.lesson(lid)["sample_count"], 1)   # 重复文案不是独立证据
        lid2 = self.cx.upsert_lesson("ssrf", "w1", "harvested", "C1", "model")
        self.cx.upsert_lesson("ssrf", "w1", "harvested", "C1", "model")
        # 同一 run 重复收割的幂等：sample 只 +1 一次（另一测试覆盖）

    def test_F1_harvest_midway_crash_rollback_idempotent(self):
        iid = self.cx.open_intent("C1", 0, 50, "v0")
        self.cx.claim(iid)
        self._make_run(solved=True)
        original = self.cx.add_fact
        calls = {"n": 0}

        def bomb(*a, **k):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("injected crash")
            return original(*a, **k)

        self.cx.add_fact = bomb
        with self.assertRaises(RuntimeError):
            self.cx.harvest(str(self.run_dir), "C1", META, iid)
        self.cx.add_fact = original
        # 事务回滚：意图仍 claimed、零 fact
        self.assertEqual(self.cx.intent(iid)["state"], "claimed")
        self.assertEqual(self.cx.conn.execute(
            "SELECT COUNT(*) c FROM cortex_fact").fetchone()["c"], 0)
        # 重跑收割 → 幂等成功
        self.cx.harvest(str(self.run_dir), "C1", META, iid)
        self.assertEqual(self.cx.intent(iid)["state"], "done")

    def test_D1_projection_determinism(self):
        self.cx.upsert_lesson("jwt", "alg=none", "harvested", "C0", "uct")
        self.cx.add_fact("C1", "failed_approach", {"approaches": ["x"]}, "tool")
        t = time.time()
        s1 = self.cx.project("C1", META, now=t)
        s2 = self.cx.project("C1", META, now=t)
        self.assertEqual(json.dumps(s1, sort_keys=True), json.dumps(s2, sort_keys=True))

    def test_U1_confidence_causal_discount(self):
        uct = self.cx.upsert_lesson("jwt", "w", "harvested", "C1", "uct")
        model = self.cx.upsert_lesson("xss", "w", "harvested", "C1", "model")
        self.assertAlmostEqual(
            self.cx.confidence(self.cx.lesson(uct)) /
            self.cx.confidence(self.cx.lesson(model)), 1 / 0.7, places=2)

    def test_I3_correct_flag_requires_platform(self):
        with self.assertRaises(ValueError):
            self.cx.add_fact("C1", "flag_submitted",
                             {"question": "flag", "answer": "F", "correct": True}, "tool")

    def test_vocabulary_normalization(self):
        self.assertEqual(normalize("XSS"), "xss")
        self.assertEqual(normalize("cross-site-scripting"), "xss")
        self.assertEqual(normalize("跨站脚本"), "xss")
        self.assertEqual(normalize("JWT"), "authentication-jwt")
        self.assertEqual(normalize("SQL注入"), "sql-injection")
        self.assertEqual(normalize("nosuchthing"), "custom:nosuchthing")

    def test_etld1(self):
        self.assertEqual(_etld1("chall-01.ctf.internal"), "ctf.internal")
        self.assertIsNone(_etld1("192.168.1.5"))
        self.assertIsNone(_etld1("localhost"))

    def test_clip_sacrifice_order(self):
        seed = {"solved": list(range(50)), "services": list(range(50)),
                "failed": [{"a": 1}], "credentials": [], "techniques": [{"t": 1}]}
        out = _clip(seed, 300)
        self.assertEqual(out["failed"], [{"a": 1}])       # 永不牺牲
        self.assertEqual(out["techniques"], [{"t": 1}])  # 首技术保留


if __name__ == "__main__":
    unittest.main()
