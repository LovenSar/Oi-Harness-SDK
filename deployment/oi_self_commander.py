"""OI self-hosted commander: platform loop for the in-house champion core.

This is the non-Claude-SDK counterpart of ``/opt/oi-agent/commander.py``.
It owns platform discovery, instance lifecycle, task.json assembly and the
per-task worker process; the actual CTF loop remains in ``champion_agent.py``
under ``/opt/oi-agent/self``.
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

ROOT = Path("/opt/oi-agent")
SELF = ROOT / "self"
STATE = SELF / "state.json"
ENV_FILE = Path(os.environ.get("OI_ENV_FILE", "/root/.env"))
WORK_ROOT = Path(os.environ.get("OI_SELF_WORK_ROOT", "/app/cases/self"))

sys.path.insert(0, str(ROOT))
from platform_client import Platform  # noqa: E402
from vpn_setup import configure_dns, target_hosts  # noqa: E402

VPN_DIR = SELF / "vpn"
_vpn_interfaces: dict[str, dict[str, Any]] = {}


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


def platform() -> Platform:
    base = env("CTFY_PLATFORM_URL", "https://ctfy.tsinghua.edu.cn")
    token = env("CTFY_TOKEN")
    competition = env("CTFY_COMPETITION_ID")
    if not token or not competition:
        raise RuntimeError("missing CTFY_TOKEN or CTFY_COMPETITION_ID")
    return Platform(base, token, competition)


def challenge_id(challenge: dict[str, Any]) -> str:
    return str(challenge.get("id") or challenge.get("challenge_id") or "")


def is_solved(challenge: dict[str, Any]) -> bool:
    return bool(challenge.get("my_fully_solved") or challenge.get("solved_by_me"))


def is_closed(challenge: dict[str, Any]) -> bool:
    return bool(challenge.get("closed") or challenge.get("is_closed"))


def difficulty_rank(challenge: dict[str, Any]) -> int:
    raw = str(challenge.get("difficulty") or "").lower()
    if raw in {"easy", "1", "beginner", "intro"}:
        return 0
    if raw in {"medium", "2"}:
        return 2
    if raw in {"hard", "3"}:
        return 4
    return 3


def pick_challenge(challenges: list[dict[str, Any]], wanted: str = "",
                   category: str = "") -> dict[str, Any] | None:
    rows = [c for c in challenges
            if challenge_id(c) and not is_solved(c) and not is_closed(c)]
    if wanted:
        rows = [c for c in rows if challenge_id(c) == wanted]
    if category:
        rows = [c for c in rows if str(c.get("category") or "").lower() == category.lower()]
    rows.sort(key=lambda c: (difficulty_rank(c), str(c.get("name") or challenge_id(c))))
    return rows[0] if rows else None


def list_instances(p: Platform) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in p.list_instances():
        iid = str(item.get("id") or item.get("instance_id") or "")
        if not iid:
            continue
        try:
            detail = p.get_instance(iid)
        except Exception:
            detail = {}
        merged = dict(item)
        merged.update(detail or {})
        merged["id"] = iid
        rows.append(merged)
    return rows


def instance_for(challenges: list[dict[str, Any]], instances: list[dict[str, Any]],
                 cid: str) -> dict[str, Any] | None:
    challenge = next((c for c in challenges if challenge_id(c) == cid), {})
    for item in instances:
        if str(item.get("challenge_id") or "") == cid:
            return item
        if item.get("name") and item.get("name") == challenge.get("name"):
            return item
    return None


def start_instance(p: Platform, cid: str, allow_instance: bool) -> dict[str, Any] | None:
    if not allow_instance:
        return None
    return p.start_instance(cid)


def endpoints(instance: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in instance.get("entry_urls") or []:
        if isinstance(item, str):
            rows.append({"url": item})
        elif isinstance(item, dict):
            rows.append(dict(item))
    for item in instance.get("services") or []:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        row.setdefault("url", row.get("url") or row.get("address") or "")
        if row.get("url"):
            rows.append(row)
    return [row for row in rows if row.get("url")]


def questions_for(challenge: dict[str, Any], instance: dict[str, Any] | None) -> list[dict[str, Any]]:
    source = (instance or {}).get("questions") or challenge.get("questions") or []
    return [dict(q) for q in source if isinstance(q, dict) and q.get("id")]


def _run(args: list[str], timeout: int = 8) -> bool:
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_vpn(platform_client: Platform, instance: dict[str, Any]) -> dict[str, Any]:
    """Bring up the per-instance WireGuard link before the worker starts."""
    iid = str(instance.get("id") or "")
    if not iid or iid in _vpn_interfaces:
        return _vpn_interfaces.get(iid, {})
    endpoint = instance.get("vpn_endpoint")
    if not isinstance(endpoint, dict) or not endpoint.get("config_url"):
        return {}
    iface = "oi" + hashlib.sha1(iid.encode("utf-8")).hexdigest()[:10]
    VPN_DIR.mkdir(parents=True, exist_ok=True)
    path = VPN_DIR / f"{iface}.conf"
    if not path.exists() and not platform_client.download_vpn_config(
            str(endpoint["config_url"]), path):
        return {}
    try:
        config = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    clean = path.with_suffix(".wg")
    if not clean.exists():
        lines = [line for line in config.splitlines()
                 if not re.match(r"^(Address|DNS|MTU|Table|PreUp|PostUp|PreDown|"
                                 r"PostDown|SaveConfig)\s*=", line, re.I)]
        clean.write_text("\n".join(lines) + "\n", encoding="utf-8")
        clean.chmod(0o600)
    address = (re.search(r"(?m)^Address\s*=\s*([^,\n]+)", config) or [None, ""])[1].strip()
    dns = [x.strip() for x in (re.search(r"(?m)^DNS\s*=\s*([^\n]+)", config) or [None, ""])[1].split(",") if x.strip()]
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
            if dns:
                configure_dns(iface, dns, target_hosts(instance))
        state["up"] = _run([wg_bin, "show", iface], timeout=5)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        state["error"] = f"{type(exc).__name__}: {exc}"
    _vpn_interfaces[iid] = state
    return state


def build_task(platform_client: Platform, challenge: dict[str, Any],
               instance: dict[str, Any] | None, work: Path, max_turns: int,
               vpn: dict[str, Any] | None = None) -> dict[str, Any]:
    cid = challenge_id(challenge)
    questions = questions_for(challenge, instance)
    instance_id = str((instance or {}).get("id") or "")
    attachments: list[dict[str, Any]] = []
    for item in (instance or {}).get("attachments") or challenge.get("attachments") or []:
        if not isinstance(item, dict):
            continue
        name = os.path.basename(str(item.get("name") or ""))
        if not name:
            continue
        dest = work / "attachments" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            ok = platform_client.download_attachment(cid, instance_id, name, dest)
        except Exception:
            ok = False
        attachments.append({"name": name, "size": item.get("size"),
                            "path": str(dest), "available": bool(ok)})

    task = {
        "schema_version": 3,
        "run_mode": "ctf-auto",
        "deliverable": "flag",
        "competition_id": platform_client.competition_id,
        "challenge": challenge,
        "challenge_id": cid,
        "target_instance": instance_id,
        "target_endpoints": endpoints(instance or {}),
        "questions": questions,
        "attachments": attachments,
        "agent_role": "instance" if instance_id else "mobile",
        "agent_slot": "self",
        "workspace_root": str(work),
        "knowledge_index": env("CTFY_KB_INDEX", "/app/cases/index/knowledge.sqlite"),
        "playbook": env("CTFY_PLAYBOOK", "/app/playbook/SKILL.md"),
        "tool_paths": ["/opt/ctf-tools/bin", "/opt/oi-agent/runtime/usr/local/bin"],
        "vpn_config": (vpn or {}).get("path"),
        "vpn_interface": (vpn or {}).get("iface"),
        "vpn_ready": bool((vpn or {}).get("up")),
        "network_topology": (instance or {}).get("network_topology"),
        "max_turns": max_turns,
        "timeout_seconds": int(os.environ.get("OI_SELF_TASK_TIMEOUT", "900")),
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


def worker_env(work: Path, allow_submit: bool, timeout: int) -> dict[str, str]:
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
    if not allow_submit:
        child.pop("CTFY_TOKEN", None)
    return child


def run_worker(work: Path, allow_submit: bool, timeout: int) -> dict[str, Any]:
    log_path = work / "worker.log"
    with log_path.open("a", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(SELF / "champion_agent.py")],
            cwd=str(work), env=worker_env(work, allow_submit, timeout),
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


def solve_one(platform_client: Platform, challenge: dict[str, Any],
              instance: dict[str, Any] | None, allow_instance: bool,
              allow_submit: bool, max_turns: int, timeout: int) -> dict[str, Any]:
    cid = challenge_id(challenge)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = WORK_ROOT / safe_name(cid) / f"self-{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    vpn = ensure_vpn(platform_client, instance) if instance else {}
    task = build_task(platform_client, challenge, instance, work, max_turns, vpn)
    result = run_worker(work, allow_submit, timeout)
    result.update({
        "challenge_id": cid,
        "challenge_name": challenge.get("name"),
        "instance_id": task["target_instance"],
        "work_dir": str(work),
        "question_count": len(task["questions"]),
    })
    return result


def summary(challenges: list[dict[str, Any]], instances: list[dict[str, Any]]) -> dict[str, Any]:
    unsolved = [c for c in challenges if challenge_id(c) and not is_solved(c) and not is_closed(c)]
    return {
        "challenge_count": len(challenges),
        "unsolved_count": len(unsolved),
        "instance_count": len(instances),
        "categories": sorted({str(c.get("category") or "?") for c in unsolved}),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="OI self-hosted commander")
    parser.add_argument("--once", action="store_true", help="run at most one task")
    parser.add_argument("--dry-run", action="store_true", help="snapshot only; no instance or worker")
    parser.add_argument("--list", action="store_true", help="print challenge candidates")
    parser.add_argument("--challenge-id", default="")
    parser.add_argument("--category", default="")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--no-instance", action="store_true")
    parser.add_argument("--no-submit", action="store_true")
    parser.add_argument("--max-turns", type=int, default=int(os.environ.get("OI_SELF_MAX_TURNS", "40")))
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("OI_SELF_TASK_TIMEOUT", "900")))
    parser.add_argument("--error-backoff", type=int,
                        default=int(os.environ.get("OI_SELF_ERROR_BACKOFF", "60")))
    args = parser.parse_args()

    load_env(ENV_FILE)
    if not truthy("OI_ALLOW_INSTANCE", True):
        args.no_instance = True
    if not truthy("OI_ALLOW_SUBMIT", True):
        args.no_submit = True

    p = platform()
    while True:
        try:
            challenges = p.list_challenges()
            instances = list_instances(p)
        except Exception as exc:
            print(f"snapshot error: {type(exc).__name__}: {exc}", flush=True)
            if not args.loop:
                return 3
            time.sleep(max(5, args.interval))
            continue

        state = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "summary": summary(challenges, instances)}
        write_json(STATE, state)
        print(json.dumps(state, ensure_ascii=False), flush=True)

        if args.list:
            for c in challenges:
                if challenge_id(c) and not is_solved(c) and not is_closed(c):
                    print(f"{challenge_id(c)}  {c.get('category')}  {c.get('difficulty')}  {c.get('name')}")
            return 0
        if args.dry_run:
            return 0

        challenge = pick_challenge(challenges, args.challenge_id, args.category)
        if challenge is None:
            print("no unsolved challenge", flush=True)
            if args.once or not args.loop:
                return 0
            time.sleep(max(5, args.interval))
            continue

        cid = challenge_id(challenge)
        instance = instance_for(challenges, instances, cid)
        if instance is None and not args.no_instance:
            try:
                instance = start_instance(p, cid, True)
            except Exception as exc:
                payload = {"stage": "start_instance", "challenge_id": cid,
                           "error": f"{type(exc).__name__}: {exc}"}
                print(json.dumps(payload, ensure_ascii=False), flush=True)
                write_json(STATE, {**state, "last_error": payload})
                if args.once or not args.loop:
                    return 4
                time.sleep(max(5, args.error_backoff))
                continue
        if instance is not None and not instance.get("questions"):
            try:
                instance = p.get_instance(str(instance.get("id")))
            except Exception:
                pass

        payload = solve_one(p, challenge, instance, not args.no_instance,
                            not args.no_submit, args.max_turns, args.timeout)
        print(json.dumps(payload, ensure_ascii=False, default=str), flush=True)
        state["last_result"] = payload
        write_json(STATE, state)
        if args.once or not args.loop:
            return 0 if payload.get("worker_exit") == 0 else 1
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
