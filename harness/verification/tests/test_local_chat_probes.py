"""Runtime probes for local chat CTF actions, progress guards, and context."""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat
from local_chat_fakes import FakeAgent
from agent_runtime.contracts import ToolCall, ToolResult
from agent_runtime.observability.probes import ctf_action_probe
from agent_runtime.storage import SQLiteRuntimeStore


class RecordingRuntime:
    """Minimal runtime double that records emit_event calls in order."""

    def __init__(self, run_id: str = "run-1"):
        self.run_id = run_id
        self.events: list[dict] = []

    def emit_event(self, kind: str, **payload) -> None:
        self.events.append({"kind": kind, "payload": payload})

    def kinds(self) -> list[str]:
        return [event["kind"] for event in self.events]

    def payloads(self, kind: str) -> list[dict]:
        return [event["payload"] for event in self.events if event["kind"] == kind]


def make_adapter(work: Path, *, domain: str = "ctf", agent=None):
    chat = local_chat.Chat(agent or FakeAgent(), work, None, domain=domain)
    adapter = local_chat.LocalChatTaskAdapter(
        chat, "x", None, None, None, "request", {"role": "user", "content": "x"})
    adapter._runtime = RecordingRuntime()
    return chat, adapter


def complete_tool(adapter, call_id: str, command: str, output: str) -> None:
    adapter.calls_by_id[call_id] = ToolCall(call_id, "bash", {"command": command})
    adapter.results_by_id[call_id] = ToolResult(call_id, "bash", output)
    event = SimpleNamespace(kind="tool_completed", payload={"call_id": call_id})
    with redirect_stdout(io.StringIO()):
        adapter._on_event(event)


class CtfActionProbeTests(unittest.TestCase):

    def test_probe_identifies_list_start_submit_and_close(self):
        cases = [
            ("curl -s 'https://bench.test/openapi/v1/challenges'",
             '{"code":"success","data":[{"id":"c-01","score":100}]}',
             "list", "", True),
            ("curl -s -X POST https://bench.test/openapi/v1/challenges/c-01/start",
             '{"code":"success","message":"container started"}',
             "start", "c-01", True),
            ("curl -s -X POST https://bench.test/openapi/v1/challenges/c-02/submit "
             "-d '{\"flag\":\"flag{0123456789abcdef}\"}'",
             '{"code":"success","message":"correct","score":250}',
             "submit", "c-02", True),
            ("curl -s -X POST https://bench.test/openapi/v1/challenges/c-03/close",
             '{"code":"success","message":"closed"}',
             "close", "c-03", True),
        ]
        for command, output, action, challenge, ok in cases:
            with self.subTest(action=action):
                probe = ctf_action_probe(command, output)
                self.assertIsNotNone(probe)
                self.assertEqual(probe["action"], action)
                self.assertEqual(probe["challenge"], challenge)
                self.assertIs(probe["ok"], ok)

    def test_probe_reports_duplicate_and_keeps_the_flag_candidate(self):
        command = ("curl -s -X POST https://bench.test/openapi/v1/challenges/c-04/submit "
                   "-d '{\"flag\":\"FLAG{deadbeefcafe}\"}'")
        output = ('{"code":"duplicate","message":"already solved",'
                  '"flag":"FLAG{deadbeefcafe}"}')

        probe = ctf_action_probe(command, output)

        self.assertEqual(probe["action"], "submit")
        self.assertEqual(probe["challenge"], "c-04")
        self.assertTrue(probe["duplicate"])
        self.assertFalse(probe["ok"])
        self.assertIn("FLAG{deadbeefcafe}", probe["flag_candidates"])
        self.assertEqual(probe["submitted_flag"], "FLAG{deadbeefcafe}")

    def test_probe_reports_invalid_state_and_falls_back_to_the_unique_code(self):
        command = ("curl -s -X POST https://bench.test/openapi/v1/challenges/submit "
                   "-d '{\"unique_code\":\"c-07\",\"flag\":\"flag{feedface01}\"}'")
        output = '{"code":"invalid_state","message":"challenge is not running"}'

        probe = ctf_action_probe(command, output)

        self.assertEqual(probe["action"], "submit")
        self.assertEqual(probe["challenge"], "c-07")
        self.assertTrue(probe["invalid_state"])
        self.assertFalse(probe["duplicate"])
        self.assertFalse(probe["ok"])

    def test_non_benchmark_command_has_no_probe(self):
        self.assertIsNone(ctf_action_probe("ls -la", "README.md"))


class GuardObservationTests(unittest.TestCase):

    def test_last_observation_describes_a_repeated_call(self):
        guard = local_chat.RunProgressGuard(notes_digest=lambda: "")

        reasons = [guard.observe("bash", {"command": "curl submit"}, "same")
                   for _ in range(local_chat.REPEATED_TOOL_LIMIT)]

        self.assertEqual(reasons[:-1], [""] * (local_chat.REPEATED_TOOL_LIMIT - 1))
        self.assertIn("same tool call", reasons[-1])
        observation = guard.last_observation
        self.assertEqual(observation["count"], local_chat.REPEATED_TOOL_LIMIT)
        self.assertEqual(observation["no_progress"], local_chat.REPEATED_TOOL_LIMIT)
        self.assertEqual(observation["reason"], reasons[-1])
        self.assertEqual(len(observation["signature"]), 16)
        self.assertEqual(observation["new_flags"], 0)
        self.assertFalse(observation["notes_changed"])
        self.assertFalse(observation["benchmark_action"])
        self.assertFalse(observation["file_written"])

    def test_a_new_flag_is_counted_and_clears_the_no_progress_counter(self):
        guard = local_chat.RunProgressGuard(notes_digest=lambda: "", no_progress_limit=2)

        self.assertEqual(guard.observe("bash", {"command": "a"}, "plain"), "")
        self.assertEqual(guard.last_observation["no_progress"], 1)
        self.assertEqual(guard.observe(
            "bash", {"command": "b"}, "flag{0123456789abcdef}"), "")

        observation = guard.last_observation
        self.assertEqual(observation["new_flags"], 1)
        self.assertEqual(observation["no_progress"], 0)
        self.assertEqual(observation["reason"], "")

    def test_the_no_progress_reason_resets_the_counter_and_is_recorded(self):
        guard = local_chat.RunProgressGuard(notes_digest=lambda: "", no_progress_limit=1)

        reason = guard.observe("bash", {"command": "a"}, "plain")

        self.assertIn("no new flag", reason)
        self.assertEqual(guard.last_observation["reason"], reason)
        self.assertEqual(guard.last_observation["no_progress"], 0)

    def test_notes_change_and_benchmark_actions_are_recorded_as_progress(self):
        notes = {"digest": ""}
        guard = local_chat.RunProgressGuard(
            notes_digest=lambda: notes["digest"], no_progress_limit=5)
        guard.observe("bash", {"command": "ls"}, "files")

        notes["digest"] = "changed"
        guard.observe("read_file", {"path": "notes.md"}, "content")
        self.assertTrue(guard.last_observation["notes_changed"])
        self.assertEqual(guard.last_observation["no_progress"], 0)

        guard.observe("bash",
                      {"command": "curl https://b.test/openapi/v1/challenges/c-01/start"},
                      '{"code":"success"}')
        self.assertTrue(guard.last_observation["benchmark_action"])

        guard.observe("bash", {"command": "bash tb.sh sub c-01 flag{abc}"},
                      '{"correct":true}')
        self.assertTrue(guard.last_observation["benchmark_action"])
        self.assertTrue(local_chat.is_benchmark_command("bash tb.sh ls"))

        guard.observe("bash",
                      {"command": 'curl "$B/openapi/v1/challenges"'}, "[]")
        self.assertTrue(guard.last_observation["benchmark_action"])


class StaleTokenGuardTests(unittest.TestCase):
    CURRENT = "65ada111-2222-3333-4444-555566667777"
    STALE = "deadbeef-0000-4000-8000-000000000000"

    def test_a_literal_token_from_an_earlier_task_is_rejected(self):
        command = f"curl -H 'BENCHMARK_TOKEN: {self.STALE}' https://bench.test/openapi/v1/challenges"

        message = local_chat.stale_benchmark_token(command, self.CURRENT)

        self.assertIn("stale BENCHMARK_TOKEN", message)
        self.assertIn(self.STALE[:8], message)
        self.assertTrue(message.startswith("Error: [not started]"))

    def test_the_current_literal_and_an_environment_reference_pass(self):
        current = f"curl -H 'BENCHMARK_TOKEN: {self.CURRENT}' https://bench.test/openapi/v1/challenges"
        variable = "curl -H 'BENCHMARK_TOKEN: $BENCHMARK_TOKEN' https://bench.test/openapi/v1/challenges"

        self.assertEqual(local_chat.stale_benchmark_token(current, self.CURRENT), "")
        self.assertEqual(local_chat.stale_benchmark_token(variable, self.CURRENT), "")
        self.assertEqual(local_chat.stale_benchmark_token(variable, ""), "")

    def test_the_chat_executor_stops_a_stale_token_before_bash(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            command = f"curl -H 'BENCHMARK_TOKEN: {self.STALE}' https://bench.test/openapi/v1/challenges"
            with patch.dict("os.environ", {"BENCHMARK_TOKEN": self.CURRENT}):
                chat = local_chat.Chat(FakeAgent(), work, None)
                output = chat._execute_tool({"tool": "bash", "command": command})

        self.assertTrue(output.startswith("Error: [not started]"))
        self.assertIn("stale BENCHMARK_TOKEN", output)
        self.assertNotIn("README.md", output)


class AdapterProbeEventTests(unittest.TestCase):

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.work = Path(self._temp.name) / "work"
        self.work.mkdir()

    def tearDown(self):
        self._temp.cleanup()

    def test_tool_completed_emits_ctf_action_then_guard_observation(self):
        _chat, adapter = make_adapter(self.work)
        command = "curl -s -X POST https://bench.test/openapi/v1/challenges/c-01/start"

        complete_tool(adapter, "call-1", command,
                      '{"code":"success","message":"started"}')

        self.assertEqual(adapter._runtime.kinds(),
                         ["ctf_action", "guard_observation"])
        action = adapter._runtime.payloads("ctf_action")[0]
        self.assertEqual(action["call_id"], "call-1")
        self.assertEqual(action["tool"], "bash")
        self.assertEqual(action["action"], "start")
        self.assertEqual(action["challenge"], "c-01")
        self.assertTrue(action["ok"])
        observation = adapter._runtime.payloads("guard_observation")[0]
        self.assertEqual(observation["call_id"], "call-1")
        self.assertEqual(observation["tool"], "bash")
        self.assertEqual(observation["count"], 1)
        self.assertEqual(observation["reason"], "")
        self.assertTrue(observation["benchmark_action"])
        self.assertEqual(observation["signature"],
                         adapter._progress.last_observation["signature"])

    def test_repeated_call_emits_one_guard_reflection(self):
        chat, adapter = make_adapter(self.work)
        command = "curl -s https://bench.test/openapi/v1/challenges"
        output = '{"code":"success","data":[]}'

        for index in range(local_chat.REPEATED_TOOL_LIMIT):
            complete_tool(adapter, f"call-{index}", command, output)

        kinds = adapter._runtime.kinds()
        self.assertEqual(kinds.count("ctf_action"), local_chat.REPEATED_TOOL_LIMIT)
        self.assertEqual(kinds.count("guard_observation"),
                         local_chat.REPEATED_TOOL_LIMIT)
        self.assertEqual(kinds.count("guard_reflection"), 1)
        reflection = adapter._runtime.payloads("guard_reflection")[0]
        self.assertIn("same tool call", reflection["reason"])
        self.assertEqual(reflection["call_id"],
                         f"call-{local_chat.REPEATED_TOOL_LIMIT - 1}")
        self.assertEqual(len(chat._steers), 1)
        self.assertIn("Step back", chat._steers[0][1])

    def test_invalid_state_emits_ctf_action_then_one_guard_stop(self):
        chat, adapter = make_adapter(self.work)
        command = ("curl -s -X POST https://bench.test/openapi/v1/challenges/submit "
                   "-d '{\"unique_code\":\"c-01\",\"flag\":\"flag{0123456789abcdef}\"}'")

        complete_tool(
            adapter, "call-stop", command,
            '{"code":"invalid_state","message":"task task_123 already finished"}')

        self.assertEqual(adapter._runtime.kinds(), ["ctf_action", "guard_stop"])
        self.assertTrue(adapter._runtime.payloads("ctf_action")[0]["invalid_state"])
        stop = adapter._runtime.payloads("guard_stop")[0]
        self.assertIn("invalid_state", stop["reason"])
        self.assertEqual(stop["call_id"], "call-stop")
        self.assertTrue(chat._cancel_event.is_set())

        adapter._stop("a later reason", call_id="call-later")
        self.assertEqual(adapter._runtime.kinds().count("guard_stop"), 1)

    def test_a_capacity_rejection_does_not_stop_the_task(self):
        chat, adapter = make_adapter(self.work)
        command = ("curl -s -X POST https://bench.test/openapi/v1/challenges/start "
                   "?unique_code=d-02")

        complete_tool(
            adapter, "call-capacity", command,
            '{"code":"invalid_state","message":"max active challenge instances reached (3)"}')

        self.assertEqual(adapter._runtime.kinds(), ["ctf_action", "guard_observation"])
        self.assertTrue(adapter._runtime.payloads("ctf_action")[0]["invalid_state"])
        self.assertFalse(chat._cancel_event.is_set())
        self.assertEqual(adapter._progress.last_observation["no_progress"], 1)

    def test_programming_domain_emits_no_ctf_action(self):
        chat, adapter = make_adapter(self.work, domain="programming")

        complete_tool(adapter, "call-prog",
                      "curl -s https://bench.test/openapi/v1/challenges",
                      '{"code":"success"}')

        self.assertEqual(adapter._runtime.kinds(), [])

    def test_probe_failures_do_not_interrupt_the_run(self):
        _chat, adapter = make_adapter(self.work)
        adapter._runtime.emit_event = lambda *args, **kwargs: 1 / 0

        with redirect_stdout(io.StringIO()):
            adapter._reflect("a reason")
            adapter._stop("a reason")
            complete_tool(adapter, "call-fail",
                          "curl -s https://bench.test/openapi/v1/challenges",
                          '{"code":"success"}')

        self.assertIn("自动提醒模型退一步检查是否在同一处停滞。",
                      [event["text"] for event in adapter.events
                       if event["kind"] == "note"])

    def test_steer_injection_is_visible_in_runtime_events(self):
        chat, adapter = make_adapter(self.work)
        chat._steers.append(("", "自动提醒：换个入口再试"))

        with redirect_stdout(io.StringIO()):
            adapter._before_model([])

        self.assertEqual(adapter._runtime.kinds(), ["steer_injected"])
        payload = adapter._runtime.payloads("steer_injected")[0]
        self.assertEqual(payload["chars"], len("自动提醒：换个入口再试"))
        self.assertEqual(payload["preview"], "自动提醒：换个入口再试")
        self.assertEqual(chat.messages[-1]["content"], "自动提醒：换个入口再试")

    def test_splice_steers_returns_the_injected_items(self):
        chat = local_chat.Chat(FakeAgent(), self.work, None)
        chat._steers.append(("input-1", "first"))

        items = chat._splice_steers([], "run-1", [])

        self.assertEqual(items, [("input-1", "first")])
        self.assertEqual(chat._steers, [])

    def test_history_compaction_emits_a_context_probe(self):
        chat, adapter = make_adapter(self.work)
        history = ([{"role": "system", "content": "s"}]
                   + [{"role": "user", "content": "x" * 10} for _ in range(40)])

        def compact(messages):
            messages[:] = [{"role": "system", "content": "summary"}]
            return "[context compacted]"

        chat.maybe_compact = compact
        with redirect_stdout(io.StringIO()):
            adapter._after_history(history)

        self.assertEqual(adapter._runtime.kinds(), ["context_compacted"])
        payload = adapter._runtime.payloads("context_compacted")[0]
        self.assertEqual(payload["trigger"], "runtime_history")
        self.assertFalse(payload["history_replaced"])
        self.assertTrue(payload["summary_present"])
        self.assertEqual(payload["original_message_count"], 41)
        self.assertEqual(payload["compacted_message_count"], 1)
        self.assertEqual(payload["original_chars"], 1 + 40 * 10)
        self.assertEqual(payload["compacted_chars"], len("summary"))

    def test_unchanged_history_emits_no_context_probe(self):
        chat, adapter = make_adapter(self.work)
        chat.maybe_compact = lambda messages: ""

        with redirect_stdout(io.StringIO()):
            adapter._after_history([{"role": "user", "content": "hi"}])

        self.assertEqual(adapter._runtime.kinds(), [])

    def test_routine_micro_compaction_adds_no_transcript_note(self):
        _chat, adapter = make_adapter(self.work)
        micro = SimpleNamespace(kind="context_compacted",
                                payload={"trigger": "micro", "micro_compacted": True})
        auto = SimpleNamespace(kind="context_compacted",
                               payload={"trigger": "auto", "micro_compacted": False})

        with redirect_stdout(io.StringIO()):
            adapter._on_event(micro)
            adapter._on_event(auto)

        notes = [event.get("text", "") for event in adapter.events
                 if event.get("kind") == "note"]
        self.assertEqual(len(notes), 1)
        self.assertIn("History was compacted", notes[0])


class RealRuntimeProbeTests(unittest.TestCase):
    """Probes reach the runtime event ledger, not only a recording double."""

    class BenchmarkAgent(FakeAgent):
        def llm(self, messages):
            self.seen.append("")
            if len(self.seen) == 1:
                return ('{"tool":"bash","command":'
                        '"curl -s https://bench.test/openapi/v1/challenges"}'), None
            return "done", None

        def parse_tool_calls(self, reply):
            if str(reply).startswith("{"):
                return [{"tool": "bash",
                         "command": "curl -s https://bench.test/openapi/v1/challenges"}]
            return []

        def run_bash(self, command, timeout=60):
            return '{"code":"success","data":[{"id":"c-01"}]}'

    def test_a_chat_run_persists_ctf_action_and_guard_observation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(self.BenchmarkAgent(), work, None, store=store)
                with redirect_stdout(io.StringIO()):
                    chat.run_turn("list challenges")

                events = store.list_events(chat.session_id)
                kinds = [event["kind"] for event in events]
                self.assertIn("ctf_action", kinds)
                self.assertIn("guard_observation", kinds)
                action = next(event["payload"] for event in events
                              if event["kind"] == "ctf_action")
                self.assertEqual(action["action"], "list")
                self.assertTrue(action["call_id"])
                observation = next(event["payload"] for event in events
                                   if event["kind"] == "guard_observation")
                self.assertTrue(observation["benchmark_action"])
                self.assertEqual(observation["count"], 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
