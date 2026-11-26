"""TSecBench commander: platform loop for the in-house champion core.

Counterpart of ``oi_self_commander.py`` for the TSecBench benchmark API
(``/openapi/v1/challenges/*``, header ``BENCHMARK_TOKEN``). It owns challenge
discovery, container lifecycle via the ``tsec-benchmark`` SDK, the range VPN
link, task.json assembly and the per-task worker process; the actual CTF loop
remains in ``champion_agent.py``. Flag submission happens here (not in the
worker) because TSecBench adjudication is a plain per-flag POST.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("OI_AGENT_ROOT", "/opt/oi-agent"))
SELF = ROOT / "self"
STATE = SELF / "state-tsec.json"
ENV_FILE = Path(os.environ.get("OI_ENV_FILE", "/root/.env"))
WORK_ROOT = Path(os.environ.get("TSEC_WORK_ROOT", "/app/cases/tsec"))
VPN_IFACE_PREFIX = "tsec"

sys.path.insert(0, os.environ.get("TSEC_SDK_PATH", "/opt/tsec-sdk"))
from tsec_benchmark import (  # noqa: E402
    TSecBenchmark, DuplicateSubmit, InvalidState, ResourceUnavailable,
    TSecError, VpnCheckError,
)

KNOWN_CATEGORIES = {"web", "pwn", "binary", "crypto", "reverse", "misc",
                    "cloud", "intranet", "forensics", "mobile", "iot"}


def load_env(path: Path) -> None:
    """Load the runtime env; systemd only gives the startup snapshot."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        if key.strip():
            os.environ[key.strip()] = value.strip().strip('"').strip("'")


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def truthy(name: str, default: bool = False) -> bool:
    raw = env(name)
    if not raw:
        return default
    return raw.lower() not in {"0", "false", "no", "off"}


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)[:80] or "task"


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{time.monotonic_ns()}")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def client() -> TSecBenchmark:
    base = env("BENCHMARK_BASE_URL")
    token = env("BENCHMARK_TOKEN")
    if not base or not token:
        raise RuntimeError("missing BENCHMARK_BASE_URL or BENCHMARK_TOKEN")
    # VPN pre-flight is explicit (ensure_vpn runs first); skip the SDK probe
    # here so --list/--dry-run work before the range link exists.
    return TSecBenchmark(base_url=base, token=token, auto_check_vpn=False)


def _run(args: list[str], timeout: int = 8) -> bool:
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_vpn() -> dict[str, Any]:
    """Bring up the range WireGuard link from the platform-issued config."""
    config_path = env("TSEC_VPN_CONFIG")
    if not config_path:
        return {"skipped": True, "up": False}
    path = Path(config_path)
    try:
        config = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"up": False, "error": f"{type(exc).__name__}: {exc}"}
    iface = VPN_IFACE_PREFIX + hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:8]
    clean = path.with_suffix(".wg")
    if not clean.exists():
        lines = [line for line in config.splitlines()
                 if not re.match(r"^(Address|DNS|MTU|Table|PreUp|PostUp|PreDown|"
                                 r"PostDown|SaveConfig)\s*=", line, re.I)]
        clean.write_text("\n".join(lines) + "\n", encoding="utf-8")
        clean.chmod(0o600)
    address = (re.search(r"(?m)^Address\s*=\s*([^,\n]+)", config) or [None, ""])[1].strip()
    allowed = [x.strip() for row in re.findall(r"(?m)^AllowedIPs\s*=\s*([^\n]+)", config)
               for x in row.split(",") if x.strip()]
    ip_bin = shutil.which("ip") or "/usr/sbin/ip"
    wg_bin = shutil.which("wg") or "/usr/bin/wg"
    state: dict[str, Any] = {"iface": iface, "path": str(path), "up": False}
    try:
        _run([ip_bin, "link", "add", iface, "type", "wireguard"])
        if not _run([wg_bin, "setconf", iface, str(clean)]):
            raise RuntimeError("wg setconf failed")
        if address:
            _run([ip_bin, "addr", "add", address, "dev", iface])
        if _run([ip_bin, "link", "set", "mtu", "1420", "up", "dev", iface]):
            for cidr in allowed:
                _run([ip_bin, "route", "replace", cidr, "dev", iface])
        state["up"] = _run([wg_bin, "show", iface], timeout=5)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        state["error"] = f"{type(exc).__name__}: {exc}"
    return state


def difficulty_rank(challenge: Any) -> int:
    raw = str(getattr(challenge, "difficulty", "") or "").lower()
    if raw in {"easy", "1", "beginner", "intro"}:
        return 0
    if raw in {"medium", "2"}:
        return 2
    if raw in {"hard", "3"}:
        return 4
    return 3


def pick_challenge(challenges: list[Any], wanted: str = "") -> Any | None:
    rows = [c for c in challenges if c.unique_code and not c.is_completed]
    if wanted:
        rows = [c for c in rows if c.unique_code == wanted]
    rows.sort(key=lambda c: (int(getattr(c, "level", 0) or 0),
                             difficulty_rank(c), c.unique_code))
    return rows[0] if rows else None


def category_of(code: str) -> str:
    head = code.split("_", 1)[0].lower()
    return head if head in KNOWN_CATEGORIES else "misc"


def questions_for(challenge: Any) -> list[dict[str, Any]]:
    count = max(1, int(getattr(challenge, "flag_count", 1) or 1))
    done = int(getattr(challenge, "correct_flag_count", 0) or 0)
    rows = []
    for index in range(1, count + 1):
        rows.append({
            "id": f"flag-{index}",
            "prompt": (f"Find flag #{index} of {count} for this challenge "
                       f"({done} already submitted). Record each distinct flag "
                       "value with record_answer under any flag-N question."),
            "mode": "text",
        })
    return rows


def endpoints_of(started: Any) -> list[dict[str, Any]]:
    rows = []
    for addr in getattr(started, "container_addr", []) or []:
        addr = str(addr).strip()
        if not addr:
            continue
        url = addr if "://" in addr else f"http://{addr}"
        rows.append({"url": url, "address": addr})
    return rows


def build_task(challenge: Any, started: Any, work: Path, max_turns: int,
               vpn: dict[str, Any]) -> dict[str, Any]:
    code = challenge.unique_code
    task = {
        "schema_version": 3,
        "run_mode": "ctf-auto",
        "deliverable": "flag",
        "competition_id": "tsecbench",
        "challenge": {
            "id": code,
            "name": code,
            "category": category_of(code),
            "difficulty": getattr(challenge, "difficulty", ""),
            "description": getattr(challenge, "description", "") or "",
            "tags": [],
        },
        "challenge_id": code,
        "target_instance": code,
        "target_endpoints": endpoints_of(started),
        "questions": questions_for(challenge),
        "attachments": [],
        "agent_role": "instance",
        "agent_slot": "tsec",
        "workspace_root": str(work),
        "knowledge_index": env("CTFY_KB_INDEX", "/app/cases/index/knowledge.sqlite"),
        "playbook": env("CTFY_PLAYBOOK", "/app/playbook/SKILL.md"),
        "tool_paths": ["/opt/ctf-tools/bin", "/opt/oi-agent/runtime/usr/local/bin"],
        "vpn_config": vpn.get("path"),
        "vpn_interface": vpn.get("iface"),
        "vpn_ready": bool(vpn.get("up")),
        "max_turns": max_turns,
        "timeout_seconds": int(env("TSEC_TASK_TIMEOUT", "1800")),
    }
    write_json(work / "task.json", task)
    return task


def _openai_provider() -> tuple[str, str, str]:
    """Pick an OpenAI-compatible endpoint; the OI env defaults to Anthropic paths."""
    key = env("OI_SELF_LLM_API_KEY") or env("LLM_FALLBACK_API_KEY") or env("LLM_API_KEY")
    base = env("OI_SELF_LLM_BASE_URL") or env("LLM_FALLBACK_BASE_URL") or env("LLM_BASE_URL")
    model = env("OI_SELF_LLM_MODEL") or env("LLM_FALLBACK_MODEL") or env("LLM_MODEL")
    if "/anthropic" in base:
        base = base.split("/anthropic", 1)[0]
    if not key or not base or not model:
        raise RuntimeError("no OpenAI-compatible LLM_API_KEY/LLM_BASE_URL/LLM_MODEL")
    return key, base.rstrip("/"), model


def worker_env(work: Path, timeout: int) -> dict[str, str]:
    child = os.environ.copy()
    key, base, model = _openai_provider()
    child.update({
        "CTFY_WORK_DIR": str(work),
        "CHAMPION_RUNTIME": "core",
        "PYTHONPATH": str(SELF),
        "PYTHONUNBUFFERED": "1",
        "CTFY_AGENT_DEADLINE_SECONDS": str(timeout),
        "LLM_API_KEY": key,
        "LLM_BASE_URL": base,
        "LLM_MODEL": model,
    })
    # Submission is commander-owned on TSecBench; the worker must not talk
    # to any other platform with leftover credentials.
    child.pop("CTFY_TOKEN", None)
    return child


def run_worker(work: Path, timeout: int) -> dict[str, Any]:
    log_path = work / "worker.log"
    with log_path.open("a", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(SELF / "champion_agent.py")],
            cwd=str(work), env=worker_env(work, timeout),
            stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            code = 124
    result: dict[str, Any] = {"worker_exit": code, "log": str(log_path)}
    try:
        result.update(json.loads((work / "result.json").read_text(encoding="utf-8")))
    except Exception as exc:
        result["result_error"] = f"{type(exc).__name__}: {exc}"
    return result


def collect_flags(result: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    for value in (result.get("answers") or {}).values():
        text = str(value or "").strip()
        if text and text not in flags:
            flags.append(text)
    return flags


def submit_flags(api: TSecBenchmark, code: str, flags: list[str],
                 allow_submit: bool) -> list[dict[str, Any]]:
    rows = []
    for flag in flags:
        if not allow_submit:
            rows.append({"flag": flag, "submitted": False})
            continue
        try:
            res = api.submit_flag(code, flag)
            rows.append({"flag": flag, "submitted": True,
                         "correct": bool(res.correct), "awarded": res.awarded,
                         "progress": f"{res.correct_flag_count}/{res.total_flag_count}"})
        except DuplicateSubmit:
            rows.append({"flag": flag, "submitted": True, "duplicate": True})
        except TSecError as exc:
            rows.append({"flag": flag, "submitted": False,
                         "error": f"{exc.code}: {exc.message}"})
    return rows


def solve_one(api: TSecBenchmark, challenge: Any, vpn: dict[str, Any],
              allow_submit: bool, max_turns: int, timeout: int) -> dict[str, Any]:
    code = challenge.unique_code
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = WORK_ROOT / safe_name(code) / f"tsec-{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    started = api.start_challenge(code)
    try:
        task = build_task(challenge, started, work, max_turns, vpn)
        # worker 进程级 MAX_TURNS 默认 50 会经 min() 压回任务上限；显式对齐，
        # 让 commander 的 --max-turns 真正生效。
        os.environ["CHAMPION_MAX_TURNS"] = str(max_turns)
        result = run_worker(work, timeout)
        flags = collect_flags(result)
        result["submissions"] = submit_flags(api, code, flags, allow_submit)
        result.update({
            "challenge_id": code,
            "container_addr": list(getattr(started, "container_addr", []) or []),
            "work_dir": str(work),
            "question_count": len(task["questions"]),
        })
        return result
    finally:
        try:
            api.close_challenge(code)
        except TSecError as exc:
            print(f"close error {code}: {exc.code}: {exc.message}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="TSecBench commander")
    parser.add_argument("--once", action="store_true", help="run at most one task")
    parser.add_argument("--dry-run", action="store_true", help="list only; no container or worker")
    parser.add_argument("--list", action="store_true", help="print challenge candidates")
    parser.add_argument("--challenge-id", default="")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--no-submit", action="store_true")
    parser.add_argument("--max-turns", type=int, default=int(os.environ.get("TSEC_MAX_TURNS", "60")))
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("TSEC_TASK_TIMEOUT", "1800")))
    parser.add_argument("--error-backoff", type=int,
                        default=int(os.environ.get("TSEC_ERROR_BACKOFF", "30")))
    args = parser.parse_args()

    load_env(ENV_FILE)
    if not truthy("TSEC_ALLOW_SUBMIT", True):
        args.no_submit = True
    deadline = float(env("TSEC_DEADLINE_EPOCH", "0") or 0)

    vpn = ensure_vpn()
    print(json.dumps({"vpn": vpn}, ensure_ascii=False), flush=True)
    api = client()
    try:
        check = api.check_vpn()
        print(f"vpn preflight ok: {check}", flush=True)
        if vpn.get("skipped"):
            # Range tunnel is managed outside this process (host OpenVPN);
            # a passing pre-flight means the worker can reach container addrs.
            vpn = {"external": True, "up": True}
    except VpnCheckError as exc:
        print(f"vpn preflight failed: {exc} detail={exc.detail}", flush=True)
        if not (args.list or args.dry_run):
            return 2

    while True:
        if deadline and time.time() > deadline:
            print("task deadline reached; stop", flush=True)
            return 0
        try:
            challenges = api.list_challenges()
        except InvalidState as exc:
            print(f"task ended: {exc.message}", flush=True)
            return 0
        except TSecError as exc:
            print(f"list error: {exc.code}: {exc.message}", flush=True)
            if not args.loop:
                return 3
            time.sleep(max(5, args.interval))
            continue

        unsolved = [c for c in challenges if not c.is_completed]
        state = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "summary": {"challenge_count": len(challenges),
                             "unsolved_count": len(unsolved),
                             "flags_done": sum(int(c.correct_flag_count or 0) for c in challenges),
                             "flags_total": sum(int(c.flag_count or 0) for c in challenges)}}
        write_json(STATE, state)
        print(json.dumps(state, ensure_ascii=False), flush=True)

        if args.list or args.dry_run:
            for c in unsolved:
                print(f"{c.unique_code}  L{c.level}  {c.difficulty}  "
                      f"{c.correct_flag_count}/{c.flag_count}  {c.description or ''}")
            return 0

        challenge = pick_challenge(challenges, args.challenge_id)
        if challenge is None:
            print("no unsolved challenge", flush=True)
            return 0
        try:
            payload = solve_one(api, challenge, vpn, not args.no_submit,
                                args.max_turns, args.timeout)
        except InvalidState as exc:
            if "max active" in str(exc.message):
                for other in challenges:
                    if getattr(other, "container_status", "") == "available":
                        api.close_challenge(other.unique_code)
                continue
            print(f"task ended: {exc.message}", flush=True)
            return 0
        except ResourceUnavailable as exc:
            print(f"range busy: {exc.message}; backoff", flush=True)
            if args.once or not args.loop:
                return 4
            time.sleep(max(5, args.error_backoff))
            continue
        except TSecError as exc:
            payload = {"stage": "solve", "challenge_id": challenge.unique_code,
                       "error": f"{exc.code}: {exc.message}"}
            print(json.dumps(payload, ensure_ascii=False), flush=True)
            if args.once or not args.loop:
                return 4
            time.sleep(max(5, args.error_backoff))
            continue

        print(json.dumps(payload, ensure_ascii=False, default=str), flush=True)
        write_json(STATE, {**state, "last_result": payload})
        if args.once or not args.loop:
            return 0 if payload.get("worker_exit") == 0 else 1
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
