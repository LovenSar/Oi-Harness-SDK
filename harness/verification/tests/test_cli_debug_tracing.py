"""Debug tracing (Langfuse OTLP/HTTP) and Promptfoo provider tests."""
from __future__ import annotations

import importlib.util
import json
import os
import site
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from harness.tools.langfuse_trace import (
    LangfuseTrace,
    TraceConfig,
    trace_config_from_env,
)

ROOT = Path(__file__).resolve().parents[3]
PROVIDER = ROOT / "harness" / "tools" / "promptfoo" / "provider.py"
CONFIG = ROOT / "harness" / "tools" / "promptfoo" / "promptfooconfig.yaml"


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[dict] = []

    def add(self, path: str, headers, body: bytes) -> None:
        self.requests.append({
            "path": path,
            "headers": {key.lower(): value for key, value in headers.items()},
            "json": json.loads(body.decode("utf-8")) if body else None,
        })


def _start_collector(recorder: _Recorder):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            recorder.add(self.path, self.headers, self.rfile.read(length))
            _json_response(self, 200, {})
    server = _LoopbackServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _start_provider():
    state = {"prompts": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            if self.path == "/v1/models":
                _json_response(self, 200, {"data": [{
                    "id": "prompt-test-model", "context_length": 8192,
                    "max_output_tokens": 1024, "tool_call": False,
                }]})
                return
            _json_response(self, 404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            if self.path != "/v1/chat/completions":
                _json_response(self, 404, {"error": "not found"})
                return
            messages = payload.get("messages") or []
            prompt = next((str(item.get("content") or "")
                           for item in reversed(messages)
                           if item.get("role") == "user"), "")
            state["prompts"].append(prompt)
            _json_response(self, 200, {
                "choices": [{"message": {"role": "assistant",
                                          "content": "TRACE_SMOKE_OK"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2},
            })
    server = _LoopbackServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state, f"http://127.0.0.1:{server.server_port}/v1"


def _safe_child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    package_paths = [*site.getsitepackages(), site.getusersitepackages()]
    env = {
        "PATH": os.defpath,
        "OI_WEB_API_KEY": "",
        "OI_WEB_STREAM": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.pathsep.join([str(ROOT), *package_paths]),
    }
    for name in ("SYSTEMROOT", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    env.update(extra or {})
    return env


def _attributes(span: dict) -> dict:
    return {item["key"]: next(iter(item["value"].values()))
            for item in span.get("attributes", [])}


class TraceConfigTests(unittest.TestCase):
    def test_disabled_without_trace_environment(self):
        self.assertIsNone(trace_config_from_env({}))

    def test_langfuse_native_keys_build_basic_auth_and_endpoint(self):
        config = trace_config_from_env({
            "LANGFUSE_HOST": "http://127.0.0.1:3000",
            "LANGFUSE_PUBLIC_KEY": "pk-test",
            "LANGFUSE_SECRET_KEY": "sk-test",
        })
        self.assertIsNotNone(config)
        self.assertEqual(config.endpoint,
                         "http://127.0.0.1:3000/api/public/otel/v1/traces")
        self.assertEqual(config.headers["Authorization"], "Bearer sk-test")
        self.assertEqual(config.headers["langfuse-project-id"], "pk-test")
        self.assertEqual(config.headers["x-langfuse-ingestion-version"], "4")

    def test_otel_base_endpoint_and_headers(self):
        config = trace_config_from_env({
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318/",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer%20abc,x-test=1",
        })
        self.assertIsNotNone(config)
        self.assertEqual(config.endpoint, "http://127.0.0.1:4318/v1/traces")
        self.assertEqual(config.headers["Authorization"], "Bearer abc")
        self.assertEqual(config.headers["x-test"], "1")

    def test_traces_endpoint_takes_priority_and_can_be_disabled(self):
        config = trace_config_from_env({
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:9/custom/traces",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9/ignored",
        })
        self.assertEqual(config.endpoint, "http://127.0.0.1:9/custom/traces")
        self.assertIsNone(trace_config_from_env({
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
            "LANGFUSE_TRACING_ENABLED": "false",
        }))


class LangfuseTraceTests(unittest.TestCase):
    def test_payload_contains_root_generation_and_tool_spans(self):
        tracer = LangfuseTrace(
            TraceConfig(endpoint="http://127.0.0.1:1/v1/traces", headers={}),
            name="oi.cli", session_id="cli-test", prompt="do work",
            model="m-test", user_id="tester")
        tracer.on_event(SimpleNamespace(kind="tool_started", payload={
            "call_id": "call-1", "name": "run_python", "ordinal": 0,
            "arguments": "{\"code\":\"print(1)\"}"}))
        tracer.on_event(SimpleNamespace(kind="tool_completed", payload={
            "call_id": "call-1", "name": "run_python", "status": "error",
            "duration_seconds": 0.25, "output_chars": 3,
            "output_preview": "bad", "error": "assert failed",
            "side_effect_unknown": False, "artifact_uri": ""}))
        response = SimpleNamespace(
            text="done", finish_reason="stop", input_tokens=11, output_tokens=5,
            request_attempts=1, incomplete=False, blocked=False, reasoning="",
            tool_calls=(), metrics={"model": "m-test", "ttft_seconds": 0.1})
        tracer.on_response(response, [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "do work"},
        ])
        tracer.finish(status="completed", output="done",
                      metadata={"input_tokens": 11, "output_tokens": 5})
        spans = tracer.payload()["resourceSpans"][0]["scopeSpans"][0]["spans"]
        by_name = {span["name"]: span for span in spans}
        self.assertEqual(set(by_name), {"oi.cli", "oi.model", "run_python"})
        root = by_name["oi.cli"]
        self.assertNotIn("parentSpanId", root)
        self.assertEqual(by_name["oi.model"]["parentSpanId"], root["spanId"])
        self.assertEqual(by_name["run_python"]["parentSpanId"], root["spanId"])
        generation = _attributes(by_name["oi.model"])
        self.assertEqual(generation["langfuse.observation.type"], "generation")
        self.assertEqual(generation["langfuse.observation.model.name"], "m-test")
        self.assertEqual(json.loads(generation["langfuse.observation.usage_details"]),
                         {"input": 11, "output": 5})
        self.assertIn("do work", generation["langfuse.observation.input"])
        tool_attrs = _attributes(by_name["run_python"])
        self.assertEqual(tool_attrs["langfuse.observation.type"], "tool")
        self.assertEqual(tool_attrs["langfuse.observation.level"], "ERROR")
        self.assertEqual(tool_attrs["langfuse.observation.status_message"],
                         "assert failed")
        self.assertEqual(by_name["run_python"]["status"]["code"], 2)
        self.assertEqual(_attributes(root)["langfuse.user.id"], "tester")


class InlineTraceCliTests(unittest.TestCase):
    def test_cli_exports_trace_when_otel_environment_is_set(self):
        collector_state = _Recorder()
        collector, collector_thread = _start_collector(collector_state)
        provider, provider_thread, state, base_url = _start_provider()
        try:
            endpoint = f"http://127.0.0.1:{collector.server_port}/v1/traces"
            with tempfile.TemporaryDirectory() as temporary:
                command = [
                    sys.executable, str(ROOT / "main.py"), "trace smoke prompt",
                    "--base-url", base_url, "--model", "prompt-test-model",
                    "--workdir", str(Path(temporary) / "work"), "--no-browser",
                ]
                finished = subprocess.run(
                    command, cwd=ROOT,
                    env=_safe_child_env({
                        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint,
                        "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic dGVzdA==",
                        "OI_TRACE_USER_ID": "promptfoo-user",
                    }),
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60)
                self.assertEqual(finished.returncode, 0, finished.stderr)
                self.assertIn("TRACE_SMOKE_OK", finished.stdout)
                self.assertIn("[trace] exported trace_id=", finished.stderr)
                self.assertEqual(state["prompts"], ["trace smoke prompt"])
            self.assertEqual(len(collector_state.requests), 1)
            request = collector_state.requests[0]
            self.assertEqual(request["path"], "/v1/traces")
            self.assertEqual(request["headers"]["authorization"], "Basic dGVzdA==")
            spans = request["json"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
            names = {span["name"] for span in spans}
            self.assertIn("oi.cli", names)
            self.assertIn("oi.model", names)
            root = next(span for span in spans if span["name"] == "oi.cli")
            attrs = _attributes(root)
            self.assertEqual(attrs["langfuse.trace.input"], "trace smoke prompt")
            self.assertEqual(attrs["langfuse.user.id"], "promptfoo-user")
            self.assertEqual(attrs["langfuse.trace.metadata.status"], "completed")
            generation = next(span for span in spans if span["name"] == "oi.model")
            gen_attrs = _attributes(generation)
            self.assertEqual(gen_attrs["langfuse.observation.type"], "generation")
            self.assertIn("trace smoke prompt", gen_attrs["langfuse.observation.input"])
            self.assertIn("TRACE_SMOKE_OK", gen_attrs["langfuse.observation.output"])
        finally:
            for server, thread in ((provider, provider_thread),
                                   (collector, collector_thread)):
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


class PromptfooProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("promptfoo_provider", PROVIDER)
        cls.provider = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.provider)

    def test_command_defaults_and_overrides(self):
        default = self.provider.build_command("hello", {})
        self.assertEqual(default[1:3], [str(ROOT / "main.py"), "hello"])
        self.assertNotIn("--base-url", default)
        configured = self.provider.build_command("hello", {
            "baseUrl": "http://127.0.0.1:1/v1", "model": "m",
            "workdir": "w"})
        self.assertIn("--base-url", configured)
        self.assertIn("http://127.0.0.1:1/v1", configured)
        self.assertIn("--model", configured)
        self.assertIn("--workdir", configured)

    def test_config_describes_python_provider_and_smoke_tests(self):
        text = CONFIG.read_text(encoding="utf-8")
        self.assertIn("id: python:provider.py", text)
        self.assertIn('"{{prompt}}"', text)
        self.assertIn("OI_PROMPTFOO_OK", text)

    def test_call_api_runs_main_cli_and_reports_usage(self):
        provider, provider_thread, state, base_url = _start_provider()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                result = self.provider.call_api(
                    "provider smoke prompt",
                    {"config": {
                        "baseUrl": base_url, "model": "prompt-test-model",
                        "workdir": str(Path(temporary) / "work"),
                    }}, {})
            self.assertNotIn("error", result)
            self.assertIn("TRACE_SMOKE_OK", result["output"])
            self.assertEqual(result["tokenUsage"],
                             {"prompt": 7, "completion": 2, "total": 9})
            self.assertEqual(result["metadata"]["exit_code"], 0)
            self.assertEqual(state["prompts"], ["provider smoke prompt"])
        finally:
            provider.shutdown()
            provider.server_close()
            provider_thread.join(timeout=5)

    @unittest.skipUnless(
        (ROOT / "_temp" / "oi-promptfoo" / "node_modules" / "promptfoo"
         / "dist" / "src" / "python" / "wrapper.py").is_file(),
        "local Promptfoo installation is not available")
    def test_promptfoo_python_wrapper_protocol(self):
        wrapper = (ROOT / "_temp" / "oi-promptfoo" / "node_modules" / "promptfoo"
                   / "dist" / "src" / "python" / "wrapper.py")
        provider, provider_thread, _state, base_url = _start_provider()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                input_path, output_path = base / "in.json", base / "out.json"
                input_path.write_text(json.dumps([
                    "wrapper smoke prompt",
                    {"config": {
                        "baseUrl": base_url, "model": "prompt-test-model",
                        "workdir": str(base / "work"),
                    }},
                    {},
                ]), encoding="utf-8")
                finished = subprocess.run(
                    [sys.executable, str(wrapper), str(PROVIDER), "call_api",
                     str(input_path), str(output_path)],
                    cwd=ROOT, env=_safe_child_env(),
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60)
                self.assertEqual(finished.returncode, 0, finished.stderr)
                wrapped = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertEqual(wrapped["type"], "final_result")
            self.assertIn("TRACE_SMOKE_OK", wrapped["data"]["output"])
        finally:
            provider.shutdown()
            provider.server_close()
            provider_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
