#!/usr/bin/env python3
"""Run champion_agent.py locally on the local machine, no Docker required.

Two modes:

  stub (default)
      Start a fake platform API on localhost, run the agent against a local
      task.json, and check result.json plus the submissions it made.  This is
      the fast loop for prompt/tool/runtime changes.

  live
      Talk to a real platform instance.  Requires CTFY_PLATFORM_URL and
      CTFY_TOKEN in the environment, and a task.json that carries
      target_instance.  Nothing is started by this script.

Examples:

  python harness/tools/local_harness.py --work _temp/harness_demo --runtime core
  python harness/tools/local_harness.py --work runs-local/CTFARENA-035 --live

The work directory must contain task.json.  With --demo it is created from a
small local challenge so the command is runnable immediately.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FLAG = "FLAG{local_harness_2026}"


class StubHandler(BaseHTTPRequestHandler):
    submissions: list[dict] = []
    expected = ""

    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/api/v1/instances/"):
            return self.reply({"id": "local-inst", "status": "ready",
                               "attack_surface": {"services": []}, "questions": []})
        if self.path.startswith("/api/v1/challenges/"):
            return self.reply({"id": "LOCAL-001", "name": "Local Harness",
                               "category": "misc", "questions": []})
        return self.reply({"items": []})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/api/v1/submissions":
            self.submissions.append(body)
            answer = str(body.get("answer") or "").strip()
            if self.expected:
                correct = answer == self.expected
            else:
                correct = answer.startswith("FLAG{") and answer.endswith("}")
            return self.reply({"correct": correct,
                               "status": "correct" if correct else "wrong"})
        return self.reply({"error": "no path"}, 404)


def make_demo(work: Path) -> None:
    (work / "attachments").mkdir(parents=True, exist_ok=True)
    (work / "attachments" / "hint.txt").write_text(DEFAULT_FLAG + "\n", encoding="utf-8")
    (work / "expected.txt").write_text(DEFAULT_FLAG + "\n", encoding="utf-8")
    task = {
        "schema_version": 3,
        "run_mode": "instance",
        "challenge": {
            "id": "LOCAL-001",
            "name": "Local Harness Debug",
            "category": "misc",
            "tags": ["file", "local"],
            "description": "Read attachments/hint.txt and submit the flag it contains.",
        },
        "questions": [{"id": "flag", "prompt": "Find the flag."}],
        "target_instance": "local-inst",
        "max_turns": 10,
        "platform_url": "http://127.0.0.1:18080",
        "deliverable": "an answer per question, submitted to POST /api/v1/submissions",
    }
    (work / "task.json").write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n",
                                    encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run champion_agent locally")
    parser.add_argument("--work", required=True, help="directory holding task.json")
    parser.add_argument("--runtime", choices=("core",), default="core")
    parser.add_argument("--max-turns", type=int, default=10)
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--live", action="store_true",
                        help="use CTFY_PLATFORM_URL/CTFY_TOKEN instead of the stub")
    parser.add_argument("--demo", action="store_true",
                        help="create a small demo task when task.json is absent")
    parser.add_argument("--llm-max-tokens", default="",
                        help="override LLM_MAX_TOKENS; empty keeps the environment value")
    args = parser.parse_args()

    work = Path(args.work).resolve()
    task_path = work / "task.json"
    if not task_path.is_file():
        if not args.demo:
            print(f"task.json not found in {work}; pass --demo to create one", file=sys.stderr)
            return 2
        make_demo(work)
        print(f"created demo task in {work}")

    expected = ""
    expected_path = work / "expected.txt"
    if expected_path.is_file():
        expected = expected_path.read_text(encoding="utf-8").strip()

    if args.live:
        if not os.environ.get("CTFY_PLATFORM_URL") or not os.environ.get("CTFY_TOKEN"):
            print("--live needs CTFY_PLATFORM_URL and CTFY_TOKEN in the environment",
                  file=sys.stderr)
            return 2
        server = None
    else:
        StubHandler.submissions = []
        StubHandler.expected = expected
        server = ThreadingHTTPServer(("127.0.0.1", args.port), StubHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ["CTFY_PLATFORM_URL"] = f"http://127.0.0.1:{args.port}"
        os.environ.setdefault("CTFY_TOKEN", "local-stub")

    os.environ["CTFY_WORK_DIR"] = str(work)
    os.environ["CHAMPION_RUNTIME"] = args.runtime
    os.environ["CHAMPION_MAX_TURNS"] = str(args.max_turns)
    if args.llm_max_tokens:
        os.environ["LLM_MAX_TOKENS"] = args.llm_max_tokens

    sys.path.insert(0, str(ROOT))
    import importlib.util
    spec = importlib.util.spec_from_file_location("champion_agent", ROOT / "harness" / "src" / "adapters" / "ctf" / "champion_agent.py")
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)

    try:
        agent.main()
        result_path = work / "result.json"
        result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else {}
        print("\n=== RESULT ===")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if server is not None:
            print("=== SUBMISSIONS ===")
            print(json.dumps(StubHandler.submissions, ensure_ascii=False, indent=2))
        solved = bool(result.get("fully_solved"))
        return 0 if solved else 1
    finally:
        if server is not None:
            server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
