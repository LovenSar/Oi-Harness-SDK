"""champion_agent 循环本地测试（mock LLM——不耗真模型）。

验证：种子投影消费 → UCT 试验记账（[TRIAL] 声明 + signal 确定性回填）→
flag 提交 → result.json + blackboard.trials 产物契约。
"""
from __future__ import annotations
import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
from oi_core.storage import atomic as _atomic
_ORIGINAL_PARSE_ENV_FILE = _atomic.parse_env_file

spec = importlib.util.spec_from_file_location(
    "champion_agent", Path(__file__).resolve().parents[3] / "harness" / "src" / "adapters" / "ctf" / "champion_agent.py")
agent = importlib.util.module_from_spec(spec)
with patch.object(_atomic, "parse_env_file", return_value={}):
    spec.loader.exec_module(agent)
agent.parse_env_file = _ORIGINAL_PARSE_ENV_FILE

from harness.tools.kb import kb_index


def setup_env(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    (root / "attachments").mkdir()
    self.old_work = agent.WORK_DIR
    agent.WORK_DIR = root
    agent.RESULT_PATH = root / "result.json"
    agent.BLACKBOARD = root / "blackboard.json"
    (root / "task.json").write_text(json.dumps({
        "schema_version": 3, "run_mode": "instance", "target_instance": "inst-1",
        "challenge": {"id": "C1", "name": "T", "category": "web", "tags": ["jwt"],
                      "description": "jwt auth"},
        "questions": [{"id": "flag", "prompt": "flag?"}]}))
    (root / "context_seed.json").write_text(json.dumps({
        "failed": [{"approaches": ["nmap sweep"]}],
        "services": [], "credentials": [],
        "techniques": [{"pattern": "authentication-jwt", "worked": "alg=none",
                        "confidence": 0.7, "assigned": "uct"}],
        "solved": []}))
    (root / "attachments" / "flag.txt").write_text("FLAG{uct_wins_2026}\n")
    return root


class AgentLoopTests(unittest.TestCase):
    def test_redact_covers_the_selected_custom_platform_token(self):
        token = "DUMMY_CUSTOM_PLATFORM_TOKEN"
        with patch.dict(os.environ, {
                "CTF_PLATFORM_TOKEN_ENV": "CUSTOM_PLATFORM_AUTH",
                "CUSTOM_PLATFORM_AUTH": token}):
            self.assertEqual(agent.redact(f"response {token}"),
                             "response [REDACTED]")

    def test_platform_configured_accepts_benchmark_base_and_token(self):
        with patch.dict(os.environ, {
                "BENCHMARK_BASE_URL": "https://benchmark.example",
                "BENCHMARK_TOKEN": "DUMMY_BENCHMARK_TOKEN"}, clear=True):
            self.assertTrue(agent.platform_configured())

    def test_worker_bash_never_inherits_platform_configuration(self):
        values = {
            "CTFY_WORKER_MODE": "1",
            "CTF_ROUTER_MANAGED_SUBMISSION": "1",
            "CTF_PLATFORM_AUTHORIZED": "1",
            "CTF_PLATFORM_BASE_ENV": "BENCHMARK_BASE_URL",
            "CTF_PLATFORM_TOKEN_ENV": "BENCHMARK_TOKEN",
            "BENCHMARK_BASE_URL": "https://current.example",
            "BENCHMARK_TOKEN": "DUMMY_CURRENT_PLATFORM_TOKEN",
            "CTF_PLATFORM_DOC": "/docs/current-platform.md",
            "CTFY_TOKEN": "DUMMY_STALE_CTFY_TOKEN",
            "CTFY_PLATFORM_URL": "https://stale.example",
            "CORTEX_AGENT_TOKEN": "DUMMY_STALE_CORTEX_TOKEN",
        }
        script = (
            "import json, os; print(json.dumps([os.getenv('BENCHMARK_BASE_URL'), "
            "bool(os.getenv('BENCHMARK_TOKEN')), os.getenv('CTF_PLATFORM_DOC'), "
            "os.getenv('CTFY_TOKEN'), os.getenv('CORTEX_AGENT_TOKEN'), "
            "os.getenv('CTF_PLATFORM_AUTHORIZED')]))")
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, values):
            output = agent.run_bash(
                "python -c " + shlex.quote(script), work_dir=temporary,
                tool_history=[])
        observed = json.loads(output)
        self.assertEqual(observed, [None, False, None, None, None, None])

        non_worker_script = (
            "import json, os; print(json.dumps([bool(os.getenv('CTFY_TOKEN')), "
            "os.getenv('CTFY_PLATFORM_URL')]))")
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {
                    "CTFY_WORKER_MODE": "",
                    "CTFY_TOKEN": "DUMMY_LOCAL_CTFY_TOKEN",
                    "CTFY_PLATFORM_URL": "https://local-ctfy.example"}):
            output = agent.run_bash(
                "python -c " + shlex.quote(non_worker_script),
                work_dir=temporary, tool_history=[])
        self.assertEqual(json.loads(output), [True, "https://local-ctfy.example"])

    def setUp(self):
        self.root = setup_env(self)
        self._runtime_patch = patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"})
        self._runtime_patch.start()
        agent._exhausted_questions.clear()
        agent._attempt_counts.clear()

    def tearDown(self):
        self._runtime_patch.stop()
        agent.WORK_DIR = self.old_work
        agent.RESULT_PATH = self.old_work / "result.json"
        agent.BLACKBOARD = self.old_work / "blackboard.json"
        agent._tool_history.clear()
        agent._exhausted_questions.clear()
        agent._attempt_counts.clear()
        self.tmp.cleanup()

    def test_signal_deterministic(self):
        bb = {"findings": [], "credentials": []}
        prev = json.loads(json.dumps(bb))
        out = "80/tcp open http\npassword=admin123"
        agent.harvest_output(bb, out)
        r = agent.signal(prev, out, "bash")
        self.assertGreaterEqual(r, 0.5)               # 新端口/凭据=进展
        self.assertEqual(agent.signal({}, "nothing", "bash"), 0.0)
        self.assertEqual(agent.signal({}, "FLAG{abcd1234}", "bash"), 1.0)
        self.assertEqual(agent.signal({}, "FLAG{flag}", "bash"), 0.0)
        self.assertEqual(agent.signal({}, "CTF{test}", "bash"), 0.0)

    def test_seed_consumed_in_prompt(self):
        task = json.loads((self.root / "task.json").read_text())
        prompt = agent.build_system_prompt(task, agent.load_seed(), {})
        self.assertIn("authentication-jwt", prompt)   # 投影 technique 注入
        self.assertIn("nmap sweep", prompt)           # 失败路径防重复
        self.assertIn("[TRIAL]", prompt)              # §18.2 制度宣示

    def test_prompt_carries_efficiency_rules(self):
        task = json.loads((self.root / "task.json").read_text())
        prompt = agent.build_system_prompt(task, {}, {})
        self.assertIn("## Efficiency", prompt)
        self.assertIn("Every turn must produce a new fact", prompt)
        self.assertIn("Test the failure branch first", prompt)
        self.assertIn("ssl-no-revoke", prompt)

    def test_the_prompt_snapshot_stays_out_of_the_current_directory(self):
        # The default workspace cannot be created on a workstation, and its
        # snapshot must not land in the directory the process started in.
        with tempfile.TemporaryDirectory() as temporary:
            blocker = Path(temporary) / "not-a-directory"
            blocker.write_text("x", encoding="utf-8")
            with tempfile.TemporaryDirectory() as elsewhere:
                previous = os.getcwd()
                os.chdir(elsewhere)
                try:
                    with patch.object(agent, "WORK_DIR", blocker / "work"):
                        agent.build_system_prompt({"challenge": {"id": "c-1"}}, {}, {})
                finally:
                    os.chdir(previous)
                self.assertFalse((Path(elsewhere) / "notes.md").exists())
                self.assertFalse((Path(elsewhere) / "notes").exists())

    def test_case_card_tags_fill_empty_platform_tags(self):
        task = {"challenge": {"id": "CTFARENA-022", "tags": [], "category": "web"}}
        enriched = agent._task_with_tags(task)
        self.assertIn("prototype_pollution", enriched["challenge"]["tags"])
        self.assertEqual(task["challenge"]["tags"], [])       # no mutation

    def test_advertised_tag_beats_description_heuristic(self):
        text = agent.load_relevant_knowledge(
            ["prototype_pollution", "nextjs"],
            "admin profile manager with roles and permissions", "web")
        self.assertTrue(text.startswith("---\nname: prototype-pollution"))
        self.assertNotIn("name: idor", text)

    def test_authorization_heuristic_runs_without_tags(self):
        text = agent.load_relevant_knowledge(
            [], "admin profile manager with roles and permissions", "web")
        self.assertIn("name: idor", text)

    def test_single_admin_mention_does_not_select_authorization_cards(self):
        text = agent.load_relevant_knowledge(
            [], "admin surface is firewalled; users personalise a profile", "web")
        self.assertNotIn("name: idor", text)

    def test_tag_alias_loads_canonical_card(self):
        text = agent.load_relevant_knowledge(["path_traversal", "lfi"], "", "web")
        self.assertIn("name: path-traversal-lfi-rfi", text)

    def test_protocol_cards_are_indexed(self):
        text = agent.load_relevant_knowledge(["graphql"], "", "web")
        self.assertIn("name: graphql", text)
        self.assertNotIn("name: sql-injection", text)

    def test_unmatched_tags_do_not_load_generic_web_cards(self):
        text = agent.load_relevant_knowledge(
            ["software_supply_chain", "sveltekit"], "", "web")
        self.assertEqual(text, "")

    def test_exact_tag_is_not_replaced_by_alias(self):
        cards = agent._kb_cards()
        self.assertEqual(agent._resolve_card("xss", cards), "xss")
        self.assertEqual(agent._resolve_card("path-traversal", cards),
                         "path-traversal-lfi-rfi")

    def test_knowledge_text_stays_within_budget(self):
        text = agent.load_relevant_knowledge(
            ["sql_injection", "xss", "ssrf"], "", "web")
        self.assertLessEqual(len(text), agent.KNOWLEDGE_CHARS)
        self.assertIn("name: sql-injection", text)
        self.assertIn("name: xss", text)
        self.assertNotIn("name: ssrf", text)

    def test_format_reminder_accepts_dsml(self):
        self.assertIn("DSML", agent.FORMAT_REMINDER)
        self.assertNotIn("Do not use native", agent.FORMAT_REMINDER)

    def test_verbatim_flag_is_treated_as_verified(self):
        task = {"challenge": {"name": "Demo", "category": "web", "tags": []}}
        prompt = agent.build_system_prompt(task, {}, {})
        self.assertIn("copied verbatim from tool output is verified", prompt)

    def test_hosted_target_endpoints_reach_the_model(self):
        task = {
            "target_instance": "inst-1",
            "target_endpoints": [
                {"label": "web", "type": "http", "url": "http://target.invalid:8080"},
                {"label": "service", "type": "tcp", "url": "target.invalid:31337"},
            ],
        }
        prompt = agent.build_system_prompt(task, {}, {})
        self.assertIn("http://target.invalid:8080", prompt)
        self.assertIn("target.invalid:31337", prompt)
        self.assertNotIn("instance_status.json", prompt)

    def test_launcher_target_services_and_status_remain_available(self):
        (self.root / "instance_status.json").write_text("{}")
        task = {"target_instance": "inst-1", "attack_surface": {
            "services": [{"host": "target.internal", "port": 8080}]}}
        prompt = agent.build_system_prompt(task, {}, {})
        self.assertIn("target.internal", prompt)
        self.assertIn("instance_status.json", prompt)

    def test_explicit_v2_runtime_is_refused_without_calling_the_model(self):
        task = json.loads((self.root / "task.json").read_text())
        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "v2"}), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "llm",
                             side_effect=RuntimeError("model-called")) as llm:
            result = agent.run_agent(task)
        llm.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_v2_retired")
        self.assertNotEqual(result["runtime"], "v2")
        self.assertIn("v2", result["reason"])

    def test_persisted_v2_checkpoint_is_refused_with_a_migration_hint(self):
        task = json.loads((self.root / "task.json").read_text())
        (self.root / "runtime_state.json").write_text(json.dumps({
            "challenge_id": "C1", "runtime": "v2", "turn": 4, "model_calls": 3,
            "plan": [{"id": "recon", "goal": "prior plan", "status": "active",
                      "evidence": ["prior evidence"]}],
            "observations": ["prior port 8080"], "failures": [],
            "last_progress_turn": 4, "last_replan_turn": -1, "stop_reason": ""
        }), encoding="utf-8")
        env = dict(os.environ)
        env.pop("CHAMPION_RUNTIME", None)
        with patch.dict(os.environ, env, clear=True), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "llm",
                             side_effect=RuntimeError("model-called")) as llm:
            result = agent.run_agent(task)
        llm.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_v2_checkpoint")
        self.assertNotEqual(result["runtime"], "v2")
        self.assertIn("core", result["reason"])

    def test_uct_untried_first(self):
        trials = {"xss": {"n": 3, "reward": 0.1, "conf": 0.6}}
        techs = [{"pattern": "xss", "confidence": 0.6, "worked": "a"},
                 {"pattern": "ssrf", "confidence": 0.4, "worked": "b"}]
        t, assigned = agent.pick_technique(trials, techs, turn=5)
        self.assertEqual(t["pattern"], "ssrf")        # 未试优先
        self.assertEqual(assigned, "uct")

    def test_parse_tool_call_infers_compact_json_shapes(self):
        self.assertEqual(agent.parse_tool_call('{"command":"cat attachments/flag.txt"}')["tool"],
                         "bash")
        self.assertEqual(agent.parse_tool_call('{"path":"attachments/flag.txt"}')["tool"],
                         "read_file")
        self.assertEqual(agent.parse_tool_call('{"query":"tomcat","category":"solve"}')["tool"],
                         "kb_search")
        self.assertEqual(agent.parse_tool_call('{"flag":"FLAG{x}"}')["tool"],
                         "submit_flag")
        self.assertEqual(agent.parse_tool_call('{"action":"domain"}')["tool"], "oob")

    def test_parse_tool_calls_strips_think_block_before_json(self):
        reply = ('<think>Login form found; test SQLi first.</think>\n'
                 '{"tool":"bash","command":"curl -sk http://target/login"}')
        calls = agent.parse_tool_calls(reply)
        self.assertEqual([call["tool"] for call in calls], ["bash"])
        self.assertEqual(calls[0]["command"], "curl -sk http://target/login")

    def test_parse_tool_call_strips_an_unclosed_think_prefix(self):
        reply = ('<think>Need the whole artifact first\n'
                 '{"tool":"read_file","path":"artifacts/200-bash.txt"}')
        call = agent.parse_tool_call(reply)
        self.assertEqual(call["tool"], "read_file")
        self.assertEqual(call["path"], "artifacts/200-bash.txt")

    def test_parse_tool_calls_accepts_an_array(self):
        calls = agent.parse_tool_calls(
            '[{"tool":"read_file","path":"a"},{"tool":"kb_search","query":"jwt"}]')
        self.assertEqual([call["tool"] for call in calls], ["read_file", "kb_search"])

    def test_parse_tool_call_repairs_an_over_escaped_dollar(self):
        slash = chr(92)
        reply = '{"tool":"bash","command":"grep -nE ' + slash * 3 + '$HOME"}'
        call = agent.parse_tool_call(reply)
        self.assertEqual(call["tool"], "bash")
        self.assertEqual(call["command"], "grep -nE " + slash + "$HOME")

    def test_parse_tool_call_keeps_valid_json_escapes(self):
        slash = chr(92)
        reply = ('{"tool":"bash","command":"echo '
                 + slash + '"hi' + slash + '" ' + slash * 2 + 'path"}')
        call = agent.parse_tool_call(reply)
        self.assertEqual(call["tool"], "bash")
        self.assertEqual(call["command"], 'echo "hi" ' + slash + 'path')

    def test_parse_tool_calls_accepts_multiple_dsml_invokes(self):
        reply = (
            '<｜｜DSML｜｜ calls>\n'
            '<｜｜DSML｜｜ invoke name="bash">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">'
            'curl -sk https://target/a</｜｜DSML｜｜ parameter>\n'
            '</｜｜DSML｜｜ invoke>\n'
            '<｜｜DSML｜｜ invoke name="bash">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">'
            'curl -sk https://target/b</｜｜DSML｜｜ parameter>\n'
            '</｜｜DSML｜｜ invoke>\n'
            '</｜｜DSML｜｜ calls>')
        calls = agent.parse_tool_calls(reply)
        self.assertEqual([call["command"] for call in calls],
                         ["curl -sk https://target/a", "curl -sk https://target/b"])

    def test_parse_tool_calls_recovers_bare_parameter_blocks(self):
        reply = (
            '<｜｜DSML｜｜ calls>\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">id</｜｜DSML｜｜ parameter>\n'
            '<｜｜DSML｜｜ parameter name="command">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">whoami</｜｜DSML｜｜ parameter>\n'
            '</｜｜DSML｜｜ calls>')
        calls = agent.parse_tool_calls(reply)
        self.assertEqual([call["command"] for call in calls], ["id", "whoami"])

    def test_parse_tool_calls_keeps_an_unclosed_invoke_name(self):
        reply = (
            '<|DSML| calls>\n'
            '<|DSML| invoke name="write_file">\n'
            '<|DSML| parameter name="path" string="true">tel.py</|DSML|>\n'
            '<|DSML| parameter name="content" string="true">print(1)</|DSML|>\n'
            '</|DSML| calls>')
        self.assertEqual(agent.parse_tool_calls(reply), [
            {"tool": "write_file", "path": "tel.py", "content": "print(1)"}])

    def test_parse_tool_calls_rejects_an_empty_dsml_invoke(self):
        reply = ('<|DSML| calls>\n<|DSML| invoke name="bash">\n'
                 '</|DSML| invoke>\n</|DSML| calls>')
        self.assertEqual(agent.parse_tool_calls(reply), [])
        self.assertTrue(agent._incomplete_tool_response(reply))

    def test_parse_tool_call_prefers_dsml_over_json_nested_in_a_command(self):
        command = ('curl -s -X PUT -H \'Content-Type: application/json\' '
                   '-d \'{"command":"whoami"}\' http://target/apis/arthas')
        reply = ('<|DSML| calls>\n'
                 '<|DSML| parameter name="command" string="true">' + command +
                 '</|DSML|>\n</|DSML| calls>')
        self.assertEqual(agent.parse_tool_call(reply),
                         {"tool": "bash", "command": command})

    def test_parse_tool_call_accepts_a_parameter_without_name(self):
        reply = ('<|DSML| calls>\n<|DSML| invoke name="bash">\n'
                 '<|DSML| parameter="command">id</|DSML| parameter>\n'
                 '</|DSML| invoke>\n</|DSML| calls>')
        self.assertEqual(agent.parse_tool_call(reply),
                         {"tool": "bash", "command": "id"})

    def test_parse_tool_call_infers_write_file_from_parameter_set(self):
        reply = ('<|DSML| parameter="path">note.txt</|DSML| parameter>\n'
                 '<|DSML| parameter="content">hello</|DSML| parameter>')
        self.assertEqual(agent.parse_tool_call(reply),
                         {"tool": "write_file", "path": "note.txt",
                          "content": "hello"})

    def test_llm_retries_a_bare_tool_marker(self):
        good = '{"tool":"bash","command":"id"}'
        with patch.object(agent, "_llm_once",
                          side_effect=[("\n\n<|DSML| calls>", None),
                                       (good, None)]) as call, \
                patch.object(agent, "LLM_RETRIES", 3):
            reply, error = agent.llm([{"role": "user", "content": "continue"}])

        self.assertEqual(reply, good)
        self.assertIsNone(error)
        self.assertEqual(call.call_count, 2)

    def test_parse_dsml_tool_call(self):
        reply = (
            '<｜｜DSML｜｜ calls>\n'
            '<｜｜DSML｜｜ invoke name="bash">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">'
            'curl -sk https://target/ | head</｜｜DSML｜｜ parameter>\n'
            '<｜｜DSML｜｜ parameter name="timeout" string="false">30</｜｜DSML｜｜ parameter>\n'
            '</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>')
        call = agent.parse_tool_call(reply)
        self.assertEqual(call["tool"], "bash")
        self.assertIn("curl", call["command"])
        self.assertEqual(call["timeout"], 30)

    def test_unclosed_dsml_parameter_drops_trailing_markers(self):
        reply = (
            '<｜｜DSML｜｜ calls>\n'
            '<｜｜DSML｜｜ invoke name="bash">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">'
            'curl -sk https://target/ | head</｜｜DSML｜｜>\n'
            '</｜｜DSML｜｜ calls>')
        call = agent.parse_tool_call(reply)
        self.assertEqual(call["command"], "curl -sk https://target/ | head")

    def test_dsml_parameter_keeps_shell_redirect_before_closing_tag(self):
        command = ('for f in a.js b.js; do curl -sS -o "$f" "https://t/$f"; '
                   'echo "== $f $(wc -c < $f)"; done')
        reply = (
            '<｜｜DSML｜｜ invoke name="bash">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">'
            f'{command}</｜｜DSML｜｜ parameter>\n'
            '</｜｜DSML｜｜ invoke>')
        call = agent.parse_tool_call(reply)
        self.assertEqual(call["command"], command)

    def test_native_tool_call_is_converted(self):
        message = {"tool_calls": [{"function": {
            "name": "bash", "arguments": '{"command": "id", "timeout": 15}'}}]}
        converted = json.loads(agent._native_tool_call(message))
        self.assertEqual(converted, {"tool": "bash", "command": "id", "timeout": 15})

    def test_all_native_tool_calls_and_provider_ids_are_preserved(self):
        message = {"tool_calls": [
            {"id": "call-a", "function": {"name": "read_file",
                                             "arguments": '{"path":"a"}'}},
            {"id": "call-b", "function": {"name": "kb_search",
                                             "arguments": '{"query":"jwt"}'}},
        ]}
        converted = json.loads(agent._native_tool_call(message))
        self.assertEqual([call["tool_call_id"] for call in converted], ["call-a", "call-b"])
        self.assertEqual([call["tool"] for call in converted], ["read_file", "kb_search"])
        parsed = agent.parse_tool_calls(json.dumps(converted))
        self.assertEqual([call["tool_call_id"] for call in parsed], ["call-a", "call-b"])

    def test_case_card_is_injected_before_generic_knowledge(self):
        card_dir = Path(self.tmp.name) / "cards"
        (card_dir / "ctf_cases").mkdir(parents=True)
        (card_dir / "ctf_cases" / "C1.md").write_text(
            "CARD-MARKER: try the hidden id field", encoding="utf-8")
        old_kb = agent.KB_DIR
        agent.KB_DIR = card_dir
        try:
            task = json.loads((self.root / "task.json").read_text())
            prompt = agent.build_system_prompt(task, {}, {})
        finally:
            agent.KB_DIR = old_kb
        self.assertIn("CARD-MARKER", prompt)
        self.assertIn("Case Notes", prompt)

    def test_prompt_uses_the_runtime_workdir(self):
        task = json.loads((self.root / "task.json").read_text())
        prompt = agent.build_system_prompt(task, {}, {})
        self.assertIn(agent.WORK_DIR.as_posix(), prompt)

    def test_local_env_file_loads_without_overriding_process_values(self):
        env_file = self.root / ".env"
        env_file.write_text(
            "LLM_MODEL=file-model\nLLM_API_KEY='file-key'\nexport LLM_BASE_URL=https://file.invalid/v1\n",
            encoding="utf-8")
        with patch.dict(os.environ, {"LLM_MODEL": "process-model"}, clear=True):
            agent._load_env_file(env_file)
            self.assertEqual(os.environ["LLM_MODEL"], "process-model")
            self.assertEqual(os.environ["LLM_API_KEY"], "file-key")
            self.assertEqual(os.environ["LLM_BASE_URL"], "https://file.invalid/v1")

    def test_router_managed_worker_skips_repository_env_file(self):
        with patch.dict(os.environ,
                        {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}), \
                patch.object(agent, "_load_env_file",
                             side_effect=AssertionError("env file read")):
            agent._load_local_env()

    def test_shared_env_parser_skips_invalid_keys_and_strips_quotes(self):
        from oi_core.storage.atomic import parse_env_file
        env_file = self.root / ".env"
        env_file.write_text(
            "# comment\nBAD KEY=1\nexport GOOD_QUOTED='v1'\nGOOD_PLAIN=v2\n",
            encoding="utf-8")
        parsed = parse_env_file(env_file)
        self.assertEqual(parsed, {"GOOD_QUOTED": "v1", "GOOD_PLAIN": "v2"})
        self.assertEqual(parse_env_file(self.root / "missing.env"), {})

    def test_opencode_model_requests_carry_a_session_header(self):
        response = {"choices": [{"message": {"content": "OK"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        with patch.dict(os.environ, {"LLM_API_KEY": "test", "LLM_MODEL": "test",
                                     "LLM_BASE_URL": "https://opencode.ai/zen/go/v1"}), \
                patch.object(agent, "request_json", return_value=response) as request:
            content, error = agent._llm_once([], 100, 10)
        self.assertIsNone(error)
        self.assertEqual(content, "OK")
        headers = request.call_args.kwargs["headers"]
        self.assertEqual(headers["x-opencode-session"], agent.LLM_SESSION_ID)

    def test_reasoning_stays_beside_the_reply(self):
        response = {"choices": [{"message": {
            "content": '{"tool": "bash", "command": "ls"}',
            "reasoning_content": "先列出工作目录",
        }}]}
        with patch.dict(os.environ, {"LLM_API_KEY": "test", "LLM_MODEL": "test",
                                     "LLM_BASE_URL": "https://model.invalid/v1"}), \
                patch.object(agent, "request_json", return_value=response):
            content, error = agent._llm_once([], 100, 10)
        self.assertIsNone(error)
        self.assertEqual(content, '{"tool": "bash", "command": "ls"}')
        self.assertEqual(agent.last_reasoning, "先列出工作目录")
        self.assertNotIn("先列出工作目录", content)

    def test_llm_retries_an_empty_content_response(self):
        with patch.object(agent, "_llm_once", side_effect=[
                ("", "model returned no text content"), ("OK", None)]) as call, \
                patch.object(agent.time, "sleep"):
            content, error = agent.llm([{"role": "user", "content": "test"}], 100, 5)
        self.assertEqual(call.call_count, 2)
        self.assertIsNone(error)
        self.assertEqual(content, "OK")

    def test_llm_retries_a_transient_gateway_error(self):
        replies = iter([("", "HTTP Error 504: Gateway Timeout"), ("ok", None)])
        with patch.object(agent, "_llm_once", side_effect=lambda *args: next(replies)), \
                patch.object(agent.time, "sleep", return_value=None):
            self.assertEqual(agent.llm([{"role": "user", "content": "x"}]), ("ok", None))

    def test_llm_cancellation_interrupts_retry_backoff(self):
        cancelled = threading.Event()
        timer = threading.Timer(0.1, cancelled.set)
        timer.start()
        try:
            with patch.object(agent, "_llm_once",
                              return_value=("", "503 Service Unavailable")) as once:
                content, error = agent.llm([], cancel_event=cancelled)
        finally:
            timer.cancel()
            timer.join(timeout=1)
        self.assertEqual(content, "")
        self.assertEqual(error, "[CANCELLED]")
        self.assertEqual(once.call_count, 1)

    def test_truncated_dsml_is_parsed(self):
        call = agent.parse_tool_call(
            '<｜｜DSML｜｜ parameter name="command" string="true">id')
        self.assertEqual(call, {"tool": "bash", "command": "id"})

    def test_submit_flag_refuses_and_points_at_the_candidate_path(self):
        """The harness refuses platform submission before any side effect."""
        result = agent.submit_flag("FLAG{uct_wins_2026}", "flag")
        self.assertTrue(result.startswith("Error: [not started]"))
        self.assertIn("Worker submission is disabled", result)
        self.assertIn("record_answer", result)
        self.assertNotIn("$CTF_PLATFORM_DOC", result)
        self.assertNotIn("bash/curl", result)
        self.assertNotIn("unique_code", result)
        self.assertNotIn("POST", result)

    def test_mcp_call_uses_the_platform_client(self):
        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def initialize(self):
                return {}

            def call_tool(self, name, arguments=None):
                return {"content": [{"type": "text", "text": f"hello {name}"}]}

            @staticmethod
            def tool_text(result):
                return result["content"][0]["text"]

        import adapters.ctf.mcp_http as mcp_http
        with patch.dict(os.environ, {"CTFY_TOKEN": "test",
                                     "CTFY_PLATFORM_URL": "https://example.invalid"}), \
                patch.object(mcp_http, "MCPHttpClient", FakeClient):
            agent._mcp_client = None
            result = agent.mcp_call("get_me", {})
            agent._mcp_client = None
        self.assertEqual(result, "hello get_me")

    def test_submit_flag_rejects_placeholder_without_spending_an_attempt(self):
        result = agent.submit_flag("FLAG{flag}", "flag")
        self.assertIn("placeholder", result)

    def test_submit_flag_never_reads_a_platform_receipt(self):
        """The Worker submission tool is disabled; Router owns platform calls."""
        with patch.object(agent, "ctfy_api") as api:
            result = agent.submit_flag("FLAG{uct_wins_2026}", "flag")
        self.assertIn("Worker submission is disabled", result)
        api.assert_not_called()

    def test_submit_flag_rejects_an_empty_answer(self):
        result = agent.submit_flag("", "flag")
        self.assertIn("non-empty", result)

    def test_submission_text_accepts_answer_aliases(self):
        self.assertEqual(agent.submission_text({"answer": "a01"}), "a01")
        self.assertEqual(agent.submission_text({"flag": "FLAG{x}"}), "FLAG{x}")
        self.assertEqual(agent.submission_text({"value": "  x  "}), "x")
        self.assertEqual(agent.submission_text({"answer": ["ssrf", "lfi"]}),
                         ["ssrf", "lfi"])
        self.assertEqual(agent.submission_text({"answers": ["ssrf"]}), ["ssrf"])

    def test_answer_shape_error_delegates_to_the_shared_verifier(self):
        task = {"questions": [{"id": "flag", "prompt": "flag"}]}
        self.assertIn("placeholder",
                      agent.answer_shape_error(task, "flag", "FLAG{flag}"))
        self.assertIn("non-empty", agent.answer_shape_error(task, "flag", ""))

    def test_submit_flag_rejects_a_non_text_answer(self):
        """Only the platform-neutral shape check remains in the kernel.

        Choice sets and multi-value comparison belong to the platform's
        answer contract, so the kernel checks that the answer is non-empty
        text and not a placeholder.
        """
        task = json.loads((self.root / "task.json").read_text())
        task["questions"] = [{"id": "technique", "mode": "multi_select",
                              "choices": ["ssrf", "lfi", "xss"]}]
        (self.root / "task.json").write_text(json.dumps(task))
        result = agent.submit_flag(["ssrf", "lfi"], "technique")
        self.assertIn("non-empty", result)

    def test_worker_flag_candidate_rejects_placeholders(self):
        with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}):
            self.assertFalse(agent.publish_worker_candidate(
                "flag", "FLAG{placeholder}"))
            self.assertFalse(agent.publish_worker_candidate("flag", "not-a-flag"))
            self.assertTrue(agent.publish_worker_candidate(
                "flag", "not-a-flag", allow_text=True))

    def test_worker_candidate_refuses_current_platform_token(self):
        token = "DUMMY_CURRENT_PLATFORM_TOKEN"
        with patch.dict(os.environ, {
                "CTFY_WORKER_MODE": "1",
                "CTF_PLATFORM_TOKEN_ENV": "CTF_TEST_PLATFORM_TOKEN",
                "CTF_TEST_PLATFORM_TOKEN": token}, clear=False):
            candidate = f"FLAG{{{token}}}"
            self.assertFalse(agent.publish_worker_candidate("flag", candidate))
        self.assertFalse((self.root / agent.WORKER_FLAGS_FILE).exists())
        self.assertFalse((self.root / agent.WORKER_EVIDENCE_FILE).exists())

    def test_worker_candidate_redacts_evidence_and_existing_flags(self):
        token = "DUMMY_CURRENT_PLATFORM_TOKEN"
        flags_path = self.root / agent.WORKER_FLAGS_FILE
        flags_path.write_text(json.dumps({"flags": [{
            "value": f"FLAG{{old-{token}}}", "question_id": "flag",
            "evidence_ref": f"worker-{token}.jsonl"}]}), encoding="utf-8")
        with patch.dict(os.environ, {
                "CTFY_WORKER_MODE": "1",
                "CTF_PLATFORM_TOKEN_ENV": "CTF_TEST_PLATFORM_TOKEN",
                "CTF_TEST_PLATFORM_TOKEN": token}, clear=False):
            with patch.object(agent, "append_tool_line",
                              wraps=agent.append_tool_line) as append_line:
                self.assertTrue(agent.publish_worker_candidate(
                    "flag", "FLAG{fresh_candidate}",
                    evidence=f"observed token {token}"))

        flags_text = flags_path.read_text(encoding="utf-8")
        evidence_text = (self.root / agent.WORKER_EVIDENCE_FILE).read_text(
            encoding="utf-8")
        ledger_text = (self.root / "ledger.md").read_text(encoding="utf-8")
        self.assertNotIn(token, flags_text)
        self.assertNotIn(token, evidence_text)
        self.assertIn("[REDACTED]", flags_text)
        self.assertIn("[REDACTED]", evidence_text)
        self.assertNotIn(token, ledger_text)
        self.assertIn("[REDACTED]", ledger_text)
        append_line.assert_called_once()
        self.assertNotIn(token, append_line.call_args.kwargs["output"])
        self.assertNotIn(token, str(append_line.call_args.kwargs["values"]))

    def test_worker_candidate_rejects_changed_or_failed_redaction(self):
        values = {
            "CTFY_WORKER_MODE": "1",
            "CTF_PLATFORM_TOKEN_ENV": "CTF_TEST_PLATFORM_TOKEN",
            "CTF_TEST_PLATFORM_TOKEN": "DUMMY_CURRENT_PLATFORM_TOKEN",
        }
        with patch.dict(os.environ, values, clear=False):
            with patch.object(agent, "redact", return_value="[REDACTED]"):
                self.assertFalse(agent.publish_worker_candidate(
                    "flag", "FLAG{changed}", allow_text=True))
            with patch.object(agent, "redact", side_effect=RuntimeError("redact")):
                self.assertFalse(agent.publish_worker_candidate(
                    "flag", "FLAG{plain}", allow_text=True))
        self.assertFalse((self.root / agent.WORKER_FLAGS_FILE).exists())
        self.assertFalse((self.root / agent.WORKER_EVIDENCE_FILE).exists())

    def test_worker_command_guard_blocks_destructive_and_unbounded_commands(self):
        remove = "r" + "m"
        with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}):
            self.assertIn("destructive", agent._worker_command_guard(
                f"{remove} -rf /", self.root))
            self.assertIn("unbounded", agent._worker_command_guard(
                "seq 1 10000", self.root))
            self.assertIn("service", agent._worker_command_guard(
                "systemctl stop nginx", self.root))
            self.assertEqual("", agent._worker_command_guard(
                "seq 1 100", self.root))

    def test_worker_blocks_host_root_search_but_keeps_scoped_search(self):
        with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}):
            for command in ("find / -maxdepth 6 -type f",
                            "find '/c/' -name example",
                            "cd . && find E:/ -name example"):
                with self.subTest(command=command):
                    self.assertIn("host root", agent._worker_command_guard(
                        command, self.root))
            for command in ("find . -type f", "find /tmp/example -name file",
                            "ssh target 'find / -name flag'"):
                with self.subTest(command=command):
                    self.assertEqual("", agent._worker_command_guard(
                        command, self.root))

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_worker_shell_reaps_children_on_exit_and_timeout(self):
        from adapters.ctf.ctf_router.watchdog import pid_alive

        for timeout_parent in (False, True):
            with self.subTest(timeout_parent=timeout_parent):
                marker = self.root / ("timed-child.pid" if timeout_parent else "child.pid")
                snippet = (
                    "import pathlib,subprocess,sys,time; "
                    "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],"
                    "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                    f"pathlib.Path({marker.name!r}).write_text(str(p.pid)); "
                    + ("time.sleep(30)" if timeout_parent else "pass"))
                child_pid = None
                try:
                    with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}):
                        result = agent.run_bash(
                            "python -c " + shlex.quote(snippet),
                            timeout=2 if timeout_parent else 10,
                            work_dir=self.root, tool_history=[])
                    self.assertTrue(marker.exists(), result)
                    child_pid = int(marker.read_text())
                    deadline = time.monotonic() + 3
                    while pid_alive(child_pid) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertFalse(pid_alive(child_pid), result)
                    if timeout_parent:
                        self.assertIn("[TIMEOUT", result)
                finally:
                    if child_pid and pid_alive(child_pid):
                        subprocess.run(["taskkill", "/PID", str(child_pid), "/F"],
                                       capture_output=True, timeout=5, check=False)

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_worker_shell_waits_until_its_job_is_attached(self):
        marker = self.root / "started.txt"
        attach = agent.WindowsProcessJob.attach
        attachment_observations = []

        def observe_attachment(pid):
            attachment_observations.append(marker.exists())
            return attach(pid)

        with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}), \
                patch.object(agent.WindowsProcessJob, "attach", side_effect=observe_attachment):
            result = agent.run_bash("printf ready > started.txt", timeout=10,
                                    work_dir=self.root, tool_history=[])

        self.assertEqual(attachment_observations, [False])
        self.assertTrue(marker.exists(), result)
        self.assertEqual(marker.read_text(), "ready")

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_worker_exit_closes_the_shell_process_job(self):
        from adapters.ctf.ctf_router.watchdog import pid_alive

        marker = self.root / "child.pid"
        snippet = (
            "import pathlib,subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
            "pathlib.Path('child.pid').write_text(str(p.pid)); time.sleep(30)")
        command = "python -c " + shlex.quote(snippet)
        script = ("from oi_core.storage import atomic; "
                  "atomic.parse_env_file = lambda _path: {}; "
                  "from adapters.ctf import champion_agent; champion_agent.run_bash("
                  f"{command!r}, timeout=30, work_dir={str(self.root)!r}, "
                  "tool_history=[])")
        env = dict(os.environ, CTFY_WORKER_MODE="1")
        env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parents[3] / "harness" / "src"), str(Path(__file__).resolve().parents[3])])
        worker = subprocess.Popen([sys.executable, "-c", script], cwd=self.root,
                                  env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        child_pid = None
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "test child did not start")
            child_pid = int(marker.read_text())
            worker.terminate()
            worker.wait(timeout=5)
            deadline = time.monotonic() + 3
            while pid_alive(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(pid_alive(child_pid), "worker left a shell child running")
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)
            if child_pid and pid_alive(child_pid):
                subprocess.run(["taskkill", "/PID", str(child_pid), "/F"],
                               capture_output=True, timeout=5, check=False)

    def test_submission_attempt_counters_are_not_driven_by_the_harness(self):
        """Worker refusal does not increment platform wrong-answer counters."""
        with patch.object(agent, "ctfy_api",
                          return_value={"correct": False, "attempts_remaining": 0}):
            first = agent.submit_flag("wrong", "flag")
            second = agent.submit_flag("again", "flag")
        self.assertIn("Worker submission is disabled", first)
        self.assertIn("Worker submission is disabled", second)
        self.assertEqual(agent._attempt_counts, {})

    def test_kb_search_unavailable_reports_it(self):
        with patch.dict(os.environ, {"CTFY_KB_INDEX": str(self.root / "missing.sqlite")}):
            self.assertIn("unavailable", agent.kb_search("tomcat"))

    def test_kb_search_and_dossier_read_from_the_index(self):
        index_path = self.root / "kb.sqlite"
        dossier = self.root / "dossier.md"
        dossier.write_text("Tomcat PUT JSP full dossier text", encoding="utf-8")
        con = sqlite3.connect(index_path)
        con.row_factory = sqlite3.Row
        kb_index.create(con)
        kb_index.insert_doc(con, {
            "id": "solve/test/one", "path": str(dossier), "category": "solve",
            "subcategory": "test", "title": "Tomcat PUT JSP", "source": "test",
            "tags": ["tomcat"], "status": "verified", "confidence": 0.9, "bytes": 1,
            "text": "Tomcat accepts a PUT request with a trailing slash and executes the JSP.",
        })
        kb_index.finalize(con)
        con.close()
        with patch.dict(os.environ, {"CTFY_KB_INDEX": str(index_path)}):
            hits = agent.kb_search("Tomcat PUT", "solve", 3)
            dossier_text = agent.read_case_dossier("one")
        self.assertIn("solve/test/one", hits)
        self.assertIn("Tomcat", hits)
        self.assertIn("full dossier text", dossier_text)

    def test_kb_tool_arguments_are_validated(self):
        self.assertIn("query", agent.tool_call_error({"tool": "kb_search", "query": ""}))
        self.assertIn("challenge_id", agent.tool_call_error({"tool": "read_case_dossier"}))
        self.assertIsNone(agent.tool_call_error(
            {"tool": "kb_search", "query": "tomcat", "category": "awd", "limit": 3}))
        self.assertIsNone(agent.tool_call_error(
            {"tool": "kb_search", "query": "tomcat", "limit": "3"}))
        self.assertIn("limit", agent.tool_call_error(
            {"tool": "kb_search", "query": "tomcat", "limit": "three"}))

    def test_write_file_without_version_gets_actionable_error(self):
        for call in (
            {"tool": "write_file", "path": "a", "content": "x"},
            {"tool": "write_file", "path": "a", "content": "x", "expected_sha256": None},
        ):
            with self.subTest(call=call):
                error = agent.tool_call_error(call)
                self.assertIn("expected_sha256", error)
                self.assertIn("'missing'", error)

    def test_prompt_mentions_kb_tools(self):
        task = json.loads((self.root / "task.json").read_text())
        prompt = agent.build_system_prompt(task, {}, {})
        self.assertIn("kb_search", prompt)
        self.assertIn("read_case_dossier", prompt)

    def test_the_prompt_carries_the_question_state_from_the_task(self):
        task = json.loads((self.root / "task.json").read_text())
        task["questions"] = [{"id": "technique", "prompt": "OWASP shortname",
                              "mode": "single_select", "choices": ["idor", "xss"],
                              "attempts_remaining": 3}]
        prompt = agent.build_system_prompt(task, {}, {})
        self.assertIn("[choices: idor, xss]", prompt)
        self.assertIn("attempts_remaining=3", prompt)

    def test_enrich_task_does_not_fetch_platform_state(self):
        """Platform question state is a runtime contract.

        The choices, attempt count and unlock state belong to the platform, so
        the harness passes the task through untouched and the model reads
        them from the platform documentation.
        """
        task = json.loads((self.root / "task.json").read_text())
        task["target_instance"] = "inst-1"
        task["platform_url"] = "https://platform.invalid"
        with patch.object(agent, "request_json") as request:
            merged = agent.enrich_task(task)
        request.assert_not_called()
        self.assertEqual(merged, task)

    def test_submit_flag_leaves_choice_validation_to_the_platform(self):
        """The harness does not infer the platform's choice set.

        Only the shape check stays in the kernel, so an unknown choice is
        passed through instead of being rejected here.
        """
        task = json.loads((self.root / "task.json").read_text())
        task["questions"] = [{"id": "technique", "prompt": "OWASP shortname",
                              "mode": "single_select", "choices": ["idor", "xss"]}]
        (self.root / "task.json").write_text(json.dumps(task))
        result = agent.submit_flag("a01", "technique")
        self.assertIn("Worker submission is disabled", result)

    def test_llm_does_not_retry_authentication_failures(self):
        for error in ("HTTP Error 401: Unauthorized", "HTTP Error 403: Forbidden",
                      "invalid API key"):
            with self.subTest(error=error), \
                    patch.object(agent, "_llm_once", return_value=("", error)) as once, \
                    patch.object(agent.time, "sleep") as sleep:
                self.assertEqual(agent.llm([{"role": "user", "content": "x"}]),
                                 ("", error))
                once.assert_called_once()
                sleep.assert_not_called()

    def test_http_model_errors_preserve_retry_class_and_retry_after(self):
        from urllib.error import HTTPError
        throttled = HTTPError("https://model.invalid", 429, "Too Many Requests",
                              {"Retry-After": "2"}, None)
        too_large = HTTPError("https://model.invalid", 413, "Payload Too Large", {}, None)
        context_rejected = HTTPError("https://model.invalid", 400, "Bad Request", {}, None)
        context_rejected.response_body = b'{"message":"maximum context length exceeded"}'

        rate_failure = agent._llm_failure_from_exception(throttled)
        context_failure = agent._llm_failure_from_exception(too_large)
        rejected_context_failure = agent._llm_failure_from_exception(context_rejected)
        bad_config = agent._llm_failure_from_exception(ValueError("timeout must be positive"))

        self.assertEqual(rate_failure.kind, "rate_limit")
        self.assertTrue(rate_failure.retryable)
        self.assertEqual(rate_failure.status_code, 429)
        self.assertEqual(rate_failure.retry_after, 2)
        self.assertEqual(context_failure.kind, "context_limit")
        self.assertFalse(context_failure.retryable)
        self.assertEqual(rejected_context_failure.kind, "context_limit")
        self.assertEqual(bad_config.kind, "unknown")
        self.assertFalse(bad_config.retryable)
        throttled.close()
        too_large.close()
        context_rejected.close()

    def test_llm_waits_for_the_server_retry_after_value(self):
        from urllib.error import HTTPError
        throttled = HTTPError("https://model.invalid", 429, "Too Many Requests",
                              {"Retry-After": "2"}, None)
        try:
            with patch.object(agent, "_llm_once",
                              side_effect=[throttled, ("ok", None)]) as once, \
                    patch.object(agent.time, "sleep") as sleep:
                self.assertEqual(agent.llm([]), ("ok", None))
                self.assertEqual(once.call_count, 2)
                sleep.assert_called_once_with(2)
        finally:
            throttled.close()

    def test_llm_returns_when_retry_after_exceeds_local_wait_limit(self):
        from urllib.error import HTTPError
        throttled = HTTPError("https://model.invalid", 429, "Too Many Requests",
                              {"Retry-After": "61"}, None)
        try:
            with patch.object(agent, "_llm_once", side_effect=throttled) as once, \
                    patch.object(agent.time, "sleep") as sleep:
                content, error = agent.llm([])
            self.assertEqual(content, "")
            self.assertEqual(error.retry_after, 61)
            once.assert_called_once()
            sleep.assert_not_called()
        finally:
            throttled.close()

    def test_core_runtime_stops_after_one_typed_authentication_failure(self):
        task = json.loads((self.root / "task.json").read_text())
        failure = agent.LLMFailure("HTTP Error 401: Unauthorized",
                                   kind="authentication", status_code=401)
        def fail_after_admission(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return "", failure

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 5), \
                patch.object(agent, "llm", side_effect=fail_after_admission) as model:
            result = agent.run_agent(task)

        self.assertEqual(model.call_count, 1)
        self.assertEqual(result["stop_reason"], "llm_error")
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["request_attempts"], 1)
        self.assertIsNone(result["input_tokens"])
        self.assertFalse(result["usage_complete"])

    def test_core_runtime_token_budget_stops_before_provider_request(self):
        task = json.loads((self.root / "task.json").read_text())
        task["max_model_tokens"] = 0

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "model_token_budget_exceeded")
        self.assertEqual(result["max_model_tokens"], 0)
        self.assertEqual(result["accounted_model_tokens"], 0)

    def test_core_replanning_and_solver_share_the_token_budget(self):
        task = json.loads((self.root / "task.json").read_text())
        task["max_model_tokens"] = 50_000
        output_limits = []

        def respond(_messages, *, max_tokens=None, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            output_limits.append(max_tokens)
            if len(output_limits) == 1:
                return "new plan", None
            return ('{"tool":"record_answer","question_id":"flag",'
                    '"answer":"candidate"}'), None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 2), \
                patch.object(agent, "should_replan", return_value=True), \
                patch.object(agent, "llm", side_effect=respond):
            result = agent.run_agent(task)

        self.assertEqual(len(output_limits), 2)
        self.assertEqual(output_limits[0], 4096)
        self.assertGreater(output_limits[1], 0)
        self.assertLess(output_limits[1], 50_000)
        self.assertEqual(result["max_model_tokens"], 50_000)
        self.assertGreater(result["accounted_model_tokens"], 0)
        self.assertLessEqual(result["accounted_model_tokens"], 50_000)

class BashToolTests(unittest.TestCase):
    def test_chat_bash_inherits_platform_credentials_but_worker_bash_does_not(self):
        # The default work directory is the container path /ctfy/work, which
        # does not exist on a workstation, so run in a directory that does.
        with tempfile.TemporaryDirectory() as temporary:
            with patch.dict("os.environ", {
                    "CTFY_TOKEN": "secret-token",
                    "CTFY_PLATFORM_URL": "https://ctfy.io",
                    "CTFY_WORKER_MODE": ""}, clear=False):
                output = agent.run_bash(
                    'printf "%s|%s" "$CTFY_TOKEN" "$CTFY_PLATFORM_URL"',
                    work_dir=temporary)
                self.assertEqual(output, "[REDACTED]|https://ctfy.io")
            with patch.dict("os.environ", {
                    "CTFY_TOKEN": "secret-token",
                    "CTFY_PLATFORM_URL": "https://ctfy.io",
                    "CTFY_WORKER_MODE": "1"}, clear=False):
                output = agent.run_bash(
                    'printf "%s|%s" "$CTFY_TOKEN" "$CTFY_PLATFORM_URL"',
                    work_dir=temporary)
                self.assertEqual(output, "|")

    @unittest.skipIf(os.name == "nt", "POSIX $PWD 路径语义在 Windows(MSYS) 不适用")
    def test_the_default_work_directory_is_created_when_it_is_missing(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "work"
            with patch.object(agent, "WORK_DIR", missing):
                output = agent.run_bash('printf %s "$PWD"')
            self.assertTrue(missing.is_dir())
            self.assertTrue(Path(output).samefile(missing))

    @unittest.skipIf(os.name == "nt", "POSIX $PWD 路径语义在 Windows(MSYS) 不适用")
    def test_the_default_work_directory_falls_back_when_it_cannot_be_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            blocker = Path(temporary) / "not-a-directory"
            blocker.write_text("x", encoding="utf-8")
            with patch.object(agent, "WORK_DIR", blocker / "work"):
                output = agent.run_bash('printf %s "$PWD"')
            self.assertFalse((blocker / "work").exists())
            self.assertTrue(Path(output).samefile(Path.cwd()))

    def test_semicolons_execute_in_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "hello.txt").write_bytes(b"alpha\n")
            (root / "listen.txt").write_bytes(b"beta\n")
            output = agent.run_bash(
                'cat hello.txt; echo "-----"; cat listen.txt', work_dir=root)
        self.assertEqual(output, "alpha\n-----\nbeta")

    def test_pipes_and_quoting_execute_in_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = agent.run_bash(
                "printf '%s\\n' one two three | grep -c two", work_dir=tmp)
        self.assertEqual(output, "1")

    def test_non_ascii_output_keeps_its_characters(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = agent.run_bash("printf '中文\\n'", work_dir=tmp)
        self.assertEqual(output, "中文")

    def test_python_child_defaults_to_utf8_stdio(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(sys.executable).as_posix()
            output = agent.run_bash(
                f'{json.dumps(python)} -c "import sys; print(sys.stdout.encoding)"',
                work_dir=tmp)
        self.assertEqual(output.lower().replace("-", ""), "utf8")

    def test_decode_falls_back_to_gb18030(self):
        self.assertEqual(agent._decode_tool_output("中文".encode("gbk")), "中文")

    def test_decode_prefers_gb18030_over_cp1252_western_codepage(self):
        from adapters.ctf.ctf_tools import files as ctf_files

        with patch("locale.getpreferredencoding", return_value="cp1252"):
            self.assertEqual(agent._decode_tool_output("中文".encode("gbk")), "中文")
            self.assertEqual(ctf_files.decode_file_text("中文内容".encode("gbk")), "中文内容")

    def test_decode_drops_incomplete_trailing_character(self):
        raw = "中文".encode("utf-8")[:-1]
        self.assertEqual(agent._decode_tool_output(raw, final=False), "中")

    def test_spawn_failure_is_marked_not_started(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(agent.subprocess, "Popen",
                             side_effect=PermissionError("[WinError 5] Access is denied")):
            output = agent.run_bash("echo hi", work_dir=tmp)
        self.assertTrue(output.startswith("Error: [not started]"))


class RunStateIsolationTests(unittest.TestCase):
    def test_submission_counters_are_isolated_between_threads(self):
        import threading
        agent._SUBMISSION_STATE.set(agent.SubmissionState())
        try:
            agent._attempt_counts["flag"] = 2
            seen = {}

            def worker():
                agent._submission_state().record_rejection("flag")
                seen["counts"] = dict(agent._attempt_counts)

            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
            self.assertEqual(seen["counts"], {"flag": 1})
            self.assertEqual(agent._attempt_counts, {"flag": 2})
        finally:
            agent._SUBMISSION_STATE.set(agent.SubmissionState())

    def test_runtime_task_is_isolated_between_threads(self):
        import threading
        agent.set_runtime_task({"questions": [{"id": "main"}]})
        try:
            seen = {}

            def worker():
                seen["runtime_task"] = agent._RUNTIME_TASK_CTX.get()

            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
            self.assertIsNone(seen["runtime_task"])
            self.assertEqual(agent._RUNTIME_TASK_CTX.get(),
                             {"questions": [{"id": "main"}]})
        finally:
            agent.set_runtime_task(None)


if __name__ == "__main__":
    unittest.main()
