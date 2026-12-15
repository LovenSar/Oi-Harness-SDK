import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 与 app.py 一致：把仓库根目录加入路径，确保能导入 agent_runtime 网关头模块。
REPO_ROOT = ROOT.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from aovs.config import validate_profile
from aovs.providers import Adapter

PROFILES_FILE = ROOT / "deployment" / "profiles.json"


def _ok_response():
    return {
        "choices": [{
            "message": {"role": "assistant", "content": "ok", "tool_calls": None},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


class DefaultProfilesTests(unittest.TestCase):
    def setUp(self):
        self.profiles = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))

    def test_two_default_profiles_present(self):
        self.assertEqual([p["id"] for p in self.profiles],
                         ["opencode-flash", "deepseek-flash"])

    def test_all_profiles_validate(self):
        for p in self.profiles:
            self.assertEqual(validate_profile(p)["id"], p["id"])

    def test_params_match_settings_diagram(self):
        for p in self.profiles:
            self.assertEqual(p["context_window"], 262144)
            self.assertEqual(p["input_budget"], 128000)
            self.assertEqual(p["max_output_tokens"], 65536)
            self.assertLessEqual(
                p["input_budget"] + p["max_output_tokens"] + p["context_safety_margin"],
                p["context_window"])

    def test_opencode_profile_injects_session_header(self):
        captured = {}

        def fake_request(url, body, headers, timeout):
            captured["headers"] = dict(headers)
            return _ok_response()

        profile = next(p for p in self.profiles if p["id"] == "opencode-flash")
        Adapter(fake_request).complete(profile, "test-key", {"messages": []})
        self.assertIn("x-opencode-session", captured["headers"])
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-key")

    def test_deepseek_profile_has_no_session_header(self):
        captured = {}

        def fake_request(url, body, headers, timeout):
            captured["headers"] = dict(headers)
            return _ok_response()

        profile = next(p for p in self.profiles if p["id"] == "deepseek-flash")
        Adapter(fake_request).complete(profile, "test-key", {"messages": []})
        self.assertNotIn("x-opencode-session", captured["headers"])
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-key")


if __name__ == "__main__":
    unittest.main()
