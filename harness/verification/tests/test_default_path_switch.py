from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from test_champion_agent import agent, setup_env


class CTFDefaultRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = setup_env(self)
        agent._exhausted_questions.clear()

    def tearDown(self):
        agent.WORK_DIR = self.old_work
        agent.RESULT_PATH = self.old_work / "result.json"
        agent.BLACKBOARD = self.old_work / "blackboard.json"
        self.tmp.cleanup()

    def _without_runtime_env(self):
        env = dict(os.environ)
        env.pop("CHAMPION_RUNTIME", None)
        return patch.dict(os.environ, env, clear=True)

    def test_fresh_workdir_without_env_defaults_to_core(self):
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        with self._without_runtime_env(), \
                patch.object(agent, "_run_agent_core",
                             return_value={"stop_reason": "core-marker"}) as core, \
                patch.object(agent, "llm",
                             side_effect=RuntimeError("legacy-loop-reached")):
            result = agent.run_agent(task)
        core.assert_called_once()
        self.assertEqual(result["stop_reason"], "core-marker")

    def test_persisted_v2_state_is_refused_with_a_migration_hint(self):
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        state = agent.RuntimeState(challenge_id="C1", runtime="v2")
        state.write(agent.WORK_DIR / "runtime_state.json")
        with self._without_runtime_env(), \
                patch.object(agent, "_run_agent_core") as core, \
                patch.object(agent, "llm",
                             side_effect=RuntimeError("legacy-loop-reached")):
            result = agent.run_agent(task)
        core.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_v2_checkpoint")
        self.assertIn("v2", result["reason"])
        self.assertNotEqual(result["runtime"], "v2")

    def test_explicit_v1_env_is_rejected_as_retired(self):
        # v1 旧循环已裁撤：显式 v1 明确报错，不降级到 core，也不调模型。
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "v1"}), \
                patch.object(agent, "_run_agent_core") as core, \
                patch.object(agent, "llm",
                             side_effect=RuntimeError("legacy-loop-reached")):
            result = agent.run_agent(task)
        core.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_v1_retired")
        self.assertIn("v1", result["reason"])
        self.assertNotEqual(result["runtime"], "v1")

    def test_persisted_v1_state_is_refused_with_a_migration_hint(self):
        # 残留 v1 检查点同样不得静默续跑。
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        state = agent.RuntimeState(challenge_id="C1", runtime="v1")
        state.write(agent.WORK_DIR / "runtime_state.json")
        with self._without_runtime_env(), \
                patch.object(agent, "_run_agent_core") as core, \
                patch.object(agent, "llm",
                             side_effect=RuntimeError("legacy-loop-reached")):
            result = agent.run_agent(task)
        core.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_v1_retired")
        self.assertIn("v1", result["reason"])
        self.assertNotEqual(result["runtime"], "v1")


if __name__ == "__main__":
    unittest.main()
