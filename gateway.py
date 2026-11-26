"""AOVS-Cortex 编排层（L2 dispatcher）——DESIGN_fusion.md v3.2 §8/§3/§4.3/§3.5。

单工作线程（平台 1 实例约束）；每题：
  ΔK 检查（409 拒绝）→ 开 Intent → 图投影种子 → solve_one 执行 → 事务收割 → 终态。
平台熔断器（3×429/5xx → 指数退避）；重启 reconcile（S1-S5）；/metrics 令牌门（S7）。
凭据：LLM key 从本目录 llm.key（部署时注入，600）；平台令牌从 env CTFY_TOKEN。
"""
from __future__ import annotations
import hashlib
import json
import io
import os
import re
import secrets
import copy
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cortex import Cortex
from vocabulary import normalize
from runtime_support import atomic_json, redact, trial_records, valid_id, StateLock, read_artifact
from http_support import request_json
from agent_broker import AgentBroker, BrokerError
from verify_result import required_questions
from brain.aovs.http_transport import DeadlineReader
from brain.aovs.util import AppError

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("CORTEX_STATE_DIR", str(BASE_DIR))).expanduser().resolve()
ENV_FILE = STATE_DIR / "gateway.env"


def _load_env_file():
    """凭据纪律 S1：环境从 gateway.env 文件读（600），永不进 argv/ps。
    env 文件不做变量展开（那是 shell 语义）——此处对值做 expandvars/expanduser，
    $HOME 字面量进 env 文件的坑由此根治。"""
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, _, v = line.partition("=")
            v = v.strip()
            if k.strip() in {"CORTEX_RUNS_DIR", "CORTEX_DB", "CORTEX_SOLVE_ONE"}:
                v = os.path.expanduser(os.path.expandvars(v))
            os.environ.setdefault(k.strip(), v)


_load_env_file()
RUNS_DIR = Path(os.environ.get("CORTEX_RUNS_DIR", str(Path.home() / "champion-runs"))).expanduser()
DB_PATH = os.environ.get("CORTEX_DB", str(STATE_DIR / "cortex.db"))
JOBS_FILE = STATE_DIR / "jobs.json"
TOKEN_FILE = Path(os.environ.get("CORTEX_GATEWAY_TOKEN_FILE", str(STATE_DIR / "token.txt")))
LLM_KEY_FILE = Path(os.environ.get("LLM_API_KEY_FILE", str(STATE_DIR / "llm.key")))
PID_FILE = STATE_DIR / "gateway.pid"
SOLVE_ONE = os.environ.get("CORTEX_SOLVE_ONE", str(BASE_DIR / "solve_one.sh"))
PORT = int(os.environ.get("CORTEX_GATEWAY_PORT", "8780"))
CHAMPION_IMAGE = os.environ.get("CHAMPION_IMAGE", "local/lovensar-agent:1.0.0-rc1")
PLATFORM = os.environ.get("CORTEX_PLATFORM_URL", "https://ctfy.tsinghua.edu.cn")
CTFY_TOKEN = os.environ.get("CTFY_TOKEN", "")
if not CTFY_TOKEN and os.environ.get("CTFY_TOKEN_FILE"):
    CTFY_TOKEN = Path(os.environ["CTFY_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
CID = os.environ.get("CORTEX_COMPETITION", "")
VALID_ID = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
TIER_BUDGETS = {0: 50, 1: 100, 2: 150, 3: 200}
TIER_TIMEOUTS = {0: 900, 1: 1500, 2: 2100, 3: 2700}

cx: Cortex | None = None
TOKEN = ""
jobs: dict[str, dict] = {}
jobs_lock = threading.RLock()
save_lock = threading.Lock()
queue: list[str] = []
queue_cv = threading.Condition(jobs_lock)
current_proc: subprocess.Popen | None = None
current_job_id: str | None = None
proc_lock = threading.Lock()
execution_slots = threading.BoundedSemaphore(2)
gateway_reconciliation_lock = threading.Lock()
worker_heartbeat = time.monotonic()
agent_broker = AgentBroker(STATE_DIR / "model-call-ledger.json")
MAX_REQUEST_KEYS_PER_JOB = 64


def _valid_request_id(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 128
            and value == value.strip()
            and all(char.isprintable() and not char.isspace() for char in value))


def _solve_request_fingerprint(challenge_id: str, payload: dict) -> str:
    request = {"challenge_id": challenge_id}
    for name in ("tier", "timeout"):
        request[name] = payload[name] if name in payload else {"default": True}
    encoded = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _idempotent_job_response(request_id: str, fingerprint: str):
    with jobs_lock:
        for job in jobs.values():
            prior = job.get("request_fingerprints", {}).get(request_id)
            if prior is None:
                continue
            if prior != fingerprint:
                return 409, {"error": "idempotency_key_conflict"}
            return 200, {"job_id": job["id"], "state": job["state"],
                         "intent_id": job["intent_id"], "deduplicated": True}
    return None


class RecoveryRequired(RuntimeError):
    """Stop dispatch while accepted work still needs restart reconciliation."""


class RequestReadTimeout(TimeoutError):
    """A request exceeded the fixed input deadline before any action ran."""


# ── 平台熔断器（§4.3：3×429/5xx → 指数退避，上限 15min）────────────────────
class Breaker:
    def __init__(self):
        self.state = "closed"          # closed | open
        self.failures = 0
        self.opened_at = 0.0
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            backoff = min(900.0, 30.0 * (2 ** min(5, max(0, self.failures - 3))))
            if time.time() - self.opened_at >= backoff:
                self.state = "closed"      # half-open：允许探活
                return True
            return False

    def record(self, ok: bool):
        with self.lock:
            if ok:
                self.failures = 0
                self.state = "closed"
                return
            self.failures += 1
            if self.failures >= 3:
                self.state = "open"
                self.opened_at = time.time()

    def retry_in_s(self) -> float:
        with self.lock:
            if self.state == "closed":
                return 0.0
            return max(0.0, min(900.0, 30.0 * (2 ** min(5, max(0, self.failures - 3)))) -
                       (time.time() - self.opened_at))


breaker = Breaker()


def platform_call(method: str, path: str, body: dict | None = None,
                  timeout: float = 30) -> dict:
    try:
        out = request_json(PLATFORM.rstrip("/") + path, CTFY_TOKEN, method, body,
                           timeout=timeout)
        breaker.record(True)
        return out
    except urllib.error.HTTPError as e:
        if e.code in (429, 500, 502, 503, 504):
            breaker.record(False)
        raise
    except (urllib.error.URLError, OSError) as e:
        breaker.record(False)
        raise RuntimeError(f"platform network: {e}") from e


def challenge_meta(challenge_id: str) -> dict:
    d = platform_call("GET", f"/api/v1/challenges/{challenge_id}?competition_id={CID}")
    return {"id": d.get("id"), "name": d.get("name"), "category": d.get("category"),
            "tags": d.get("tags") or [], "description": d.get("description") or "",
            "difficulty": d.get("difficulty"), "questions": d.get("questions") or []}


def llm_key() -> str:
    return (LLM_KEY_FILE.read_text(encoding="utf-8").strip() if LLM_KEY_FILE.exists()
            else os.environ.get("LLM_API_KEY", ""))


def get_token() -> str:
    if TOKEN_FILE.exists():
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if len(tok) < 32:
            raise ValueError("gateway token file is empty or invalid")
        return tok
    tok = secrets.token_urlsafe(32)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(tok)
    print("[gateway] token generated in token.txt", flush=True)
    return tok


def cleanup_owned_resources():
    """Recover only containers and platform instances created by this stack."""
    stack = os.environ.get("CORTEX_STACK_ID", "binshao")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", stack):
        raise ValueError("invalid CORTEX_STACK_ID")
    response = subprocess.run(["docker", "ps", "-aq", "--filter", "label=aovs.stack=" + stack],
                              capture_output=True, text=True, timeout=10, check=True)
    for container_id in response.stdout.split():
        if re.fullmatch(r"[a-f0-9]{12,64}", container_id):
            subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, timeout=20, check=True)
    cleanup_instance_records()


def cleanup_instance_records():
    global worker_heartbeat
    for record in (RUNS_DIR / ".instances").glob("job-*.json"):
        worker_heartbeat = time.monotonic()
        data = read_artifact(record)
        iid = data.get("instance_id")
        if not valid_id(iid):
            raise ValueError("invalid trusted instance record")
        try:
            platform_call("DELETE", f"/api/v1/instances/{iid}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
        record.unlink()


CODE_FINGERPRINT = __import__('hashlib').sha256(Path(__file__).read_bytes()).hexdigest()


def _atomic(path: Path, data):
    atomic_json(path, redact(data, (TOKEN, CTFY_TOKEN, llm_key())))


def save_jobs():
    # The lock order also lets admission persist before a concurrent request sees it.
    with jobs_lock, save_lock:
        snap = copy.deepcopy(jobs)
        _atomic(JOBS_FILE, snap)


def load_jobs():
    global jobs
    loaded = json.loads(JOBS_FILE.read_text(encoding="utf-8")) if JOBS_FILE.exists() else {}
    states = {"queued", "running", "interrupted", "done", "finished_unsolved", "failed", "cancelled"}
    if not isinstance(loaded, dict):
        raise ValueError("jobs.json is invalid; restore a backup before restarting")
    seen_intents = set()
    seen_request_ids = set()
    for jid, job in loaded.items():
        if (not isinstance(job, dict) or not valid_id(jid) or job.get("id") != jid
                or not valid_id(job.get("challenge_id")) or not isinstance(job.get("state"), str)
                or job["state"] not in states
                or type(job.get("intent_id")) is not int or job["intent_id"] < 1
                or type(job.get("tier")) is not int or job["tier"] not in TIER_BUDGETS
                or type(job.get("timeout")) is not int or not 300 <= job["timeout"] <= 7200
                or not isinstance(job.get("runtime_mode", "core"), str)
                or job.get("runtime_mode", "core") not in {"core"}
                or not isinstance(job.get("meta"), dict)):
            raise ValueError("jobs.json contains an invalid job; restore a backup before restarting")
        job.setdefault("runtime_mode", "core")
        request_fingerprints = job.get("request_fingerprints", {})
        if (not isinstance(request_fingerprints, dict)
                or len(request_fingerprints) > MAX_REQUEST_KEYS_PER_JOB):
            raise ValueError("jobs.json contains invalid request idempotency records")
        for request_id, fingerprint in request_fingerprints.items():
            if (not _valid_request_id(request_id)
                    or not isinstance(fingerprint, str)
                    or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
                    or request_id in seen_request_ids):
                raise ValueError("jobs.json contains invalid request idempotency records")
            seen_request_ids.add(request_id)
        if job["intent_id"] in seen_intents:
            raise ValueError("persisted jobs share an intent")
        seen_intents.add(job["intent_id"])
        job_run_dir(job)
        intent = cx.intent(job["intent_id"])
        if intent and intent["challenge_id"] != job["challenge_id"]:
            raise ValueError("persisted job intent belongs to another challenge")
    jobs = loaded
    queue.clear()
    # S1：running → interrupted
    for j in jobs.values():
        if j.get("state") == "running":
            j["state"] = "interrupted"
            j.setdefault("detail", "gateway restarted mid-run")
        elif j.get("state") == "queued":
            intent = cx.intent(j.get("intent_id", 0))
            if (RUNS_DIR / ".verified" / (j["id"] + ".json")).exists():
                j["state"] = "interrupted"
            elif intent and intent["state"] in {"open", "claimed"}:
                if intent["state"] == "claimed":
                    with cx.lock:
                        cx._cas(intent["id"], "claimed", "open")
                queue.append(j["id"])
            else:
                j.update(state="interrupted", detail="queued intent is no longer open")


def job_run_dir(job):
    if not valid_id(job.get("challenge_id")) or not valid_id(job.get("id")):
        raise ValueError("invalid persisted job identity")
    root = RUNS_DIR.resolve()
    path = Path(job.get("run_dir") or root / job["challenge_id"]).resolve()
    path.relative_to(root)
    if path == root:
        raise ValueError("job directory must be below runs root")
    return path


def verified_result(job):
    path = RUNS_DIR.resolve() / ".verified" / (job["id"] + ".json")
    result = read_artifact(path)
    if not isinstance(result, dict) or result.get("verification_source") != "launcher_platform":
        raise ValueError("trusted platform verification missing")
    return result


def _ctf_domain_outcome(job, result, harvest_summary):
    from agent_runtime.domains.ctf_gateway_reconciliation import gateway_domain_outcome
    return gateway_domain_outcome(
        job["id"], job.get("meta") or {}, result, harvest_summary,
    ).to_dict()


def _ctf_runtime_has_pending(run_dir: Path, runtime_mode: str) -> bool:
    if runtime_mode != "core":
        return False
    database = run_dir / "runtime.sqlite3"
    checkpoint = run_dir / "runtime_state.json"
    if not database.exists() and not checkpoint.exists():
        return False
    if (database.is_symlink() or checkpoint.is_symlink()
            or not database.is_file() or not checkpoint.is_file()):
        return True
    try:
        from agent_runtime.domains.ctf_reconciliation import CTFReconciliationService
        return bool(CTFReconciliationService(run_dir).list_pending())
    except Exception:
        # A damaged or half-written runtime checkpoint must not be harvested as
        # though every external operation had a known outcome.
        return True


def _reconcile_ctf_runtime(job, run_dir: Path) -> dict:
    if job.get("runtime_mode", "core") != "core":
        return {"state": "not_applicable", "reconciled": [], "pending": []}
    database = run_dir / "runtime.sqlite3"
    checkpoint = run_dir / "runtime_state.json"
    if not database.exists() and not checkpoint.exists():
        return {"state": "not_applicable", "reconciled": [], "pending": []}
    if (database.is_symlink() or checkpoint.is_symlink()
            or not database.is_file() or not checkpoint.is_file()):
        return {"state": "error", "error": "CTF runtime journal files are missing or unsafe"}
    try:
        from agent_runtime.domains.ctf_reconciliation import CTFReconciliationService
        pending = CTFReconciliationService(run_dir).list_pending()
        if not pending:
            return {"state": "clear", "reconciled": [], "pending": []}
        if not any(item.get("tool_name") == "submit_flag" for item in pending):
            return {"state": "pending", "reconciled": [], "pending": pending}
        if not CTFY_TOKEN:
            return {"state": "error", "error": "platform credentials unavailable",
                    "pending": pending}

        from agent_runtime.domains.ctf_gateway_reconciliation import reconcile_gateway_submissions
        from verify_result import required_questions
        verified_root = RUNS_DIR.resolve() / ".verified"
        verified_path = verified_root / (job["id"] + ".json")
        if verified_root.is_symlink() or verified_path.is_symlink():
            return {"state": "error", "error": "trusted receipt path is unsafe"}

        def fetch(challenge_id, *, limit, offset):
            query = urlencode({"challenge_id": challenge_id, "limit": limit, "offset": offset})
            return platform_call("GET", "/api/v1/submissions?" + query, timeout=15)

        return reconcile_gateway_submissions(
            run_dir, verified_path,
            job["challenge_id"], required_questions(job.get("meta")), fetch,
        )
    except Exception as exc:
        return {"state": "error", "error": redact(str(exc), (TOKEN, CTFY_TOKEN, llm_key()))[:200]}


def _reconcile_interrupted_job(job_id: str) -> tuple[int, dict]:
    if not gateway_reconciliation_lock.acquire(blocking=False):
        return 429, {"error": "reconciliation_busy"}
    try:
        with proc_lock:
            if current_job_id == job_id:
                return 409, {"error": "job_still_active"}
        with jobs_lock:
            job = jobs.get(job_id)
            if job is None:
                return 404, {"error": "no_job"}
            if job.get("state") != "interrupted":
                return 409, {"error": "job_not_interrupted"}
            run_dir = job_run_dir(job)

        report = _reconcile_ctf_runtime(job, run_dir)
        pending = _ctf_runtime_has_pending(run_dir, job.get("runtime_mode", "core"))
        if pending:
            with jobs_lock:
                job["runtime_reconciliation"] = report
                job["detail"] = "CTF runtime operations still need reconciliation"
                save_jobs()
            return 409, {"state": "pending", "runtime_reconciliation": report}

        receipt_path = RUNS_DIR.resolve() / ".verified" / (job_id + ".json")
        candidate_path = run_dir / "result.json"
        if not receipt_path.exists() and not candidate_path.exists():
            return 409, {"error": "trusted_result_unavailable"}
        from verify_result import finalize
        result = finalize(receipt_path, candidate_path)
        trusted = verified_result(job)
        intent = cx.intent(job["intent_id"])
        if not intent or intent.get("state") != "claimed":
            return 409, {"error": "intent_not_claimed"}
        summary = cx.harvest(str(run_dir), job["challenge_id"], job["meta"],
                             job["intent_id"], trusted)
        domain_outcome = _ctf_domain_outcome(job, trusted, summary)
        state = ("done" if summary["solved"] else "failed" if summary["infra_failure"]
                 else "finished_unsolved")
        with jobs_lock:
            job.update(state=state, result=result, runtime_reconciliation=report,
                       domain_outcome=domain_outcome,
                       detail="platform submission reconciliation completed",
                       finished_ts=time.time(),
                       finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
            save_jobs()
        return 200, {"state": state, "result": result,
                     "domain_outcome": domain_outcome,
                     "runtime_reconciliation": report}
    finally:
        gateway_reconciliation_lock.release()


def fail_intent(intent_id, reason):
    """Settle restored or aborted work even when it never reached claim."""
    with cx.lock:
        intent = cx.intent(intent_id)
        if intent and intent["state"] == "open":
            cx.claim(intent_id)
        cx.fail(intent_id, 0, {"stop_reason": reason, "infra_failure": True})


def reconcile():
    """§3.5 S1-S5：重启后收敛图与意图。"""
    for j in jobs.values():
        if j.get("state") != "interrupted":
            if j.get("state") == "failed":
                fail_intent(j["intent_id"], "recovered_failed_job")
            elif j.get("state") == "cancelled":
                cx.cancel(j["intent_id"])
            continue
        iid = j.get("intent_id")
        intent = cx.intent(iid) if iid else None
        if intent and intent["state"] == "archived":
            j.update(state="cancelled", finished_ts=time.time(),
                     finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
            continue
        run_dir = job_run_dir(j)
        result = RUNS_DIR.resolve() / ".verified" / (j["id"] + ".json")
        if _ctf_runtime_has_pending(run_dir, j.get("runtime_mode", "core")):
            j.update(state="interrupted", detail="CTF runtime operations still need reconciliation")
            continue
        if iid and result.exists():
            try:
                trusted = verified_result(j)
                if intent and intent["state"] == "open":
                    cx.claim(iid)
                summary = cx.harvest(str(run_dir), j["challenge_id"], j.get("meta") or {}, iid, trusted)
                j["domain_outcome"] = _ctf_domain_outcome(j, trusted, summary)
                j["result"] = trusted
                j["state"] = ("done" if summary["solved"] else "failed" if summary["infra_failure"]
                              else "finished_unsolved")
            except Exception as exc:
                j["state"] = "interrupted"
                j["detail"] = f"reconcile: {exc}"[:200]
                # A transient DB/storage error must not make accepted evidence
                # impossible to harvest on the next recovery attempt.
                raise RecoveryRequired(j["detail"]) from exc
        elif iid:
            fail_intent(iid, "interrupted")
            j["state"] = "failed"
            j["detail"] = "reconcile: no result"
        j.update(finished_ts=time.time(), finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    cx.audit("dispatcher", "reconcile", f"jobs={len(jobs)}")
    known = {j.get("intent_id") for j in jobs.values()}
    for intent in cx.intents():
        if intent["id"] not in known and intent["state"] in {"open", "claimed"}:
            cx.cancel(intent["id"])
            cx.audit("dispatcher", "orphan_intent", str(intent["id"]))
    save_jobs()


def enforce_leases(max_age_s: float = 900.0) -> int:
    """§1.3 claim 租约兜底：claimed 超时未终态 → failed（活性保证的执行点）。"""
    global worker_heartbeat
    now = time.time()
    n = 0
    with jobs_lock:
        active = {j.get("intent_id") for j in jobs.values() if j["state"] in {"queued", "running"}}
    for row in cx.intents():
        worker_heartbeat = time.monotonic()
        if row["state"] != "claimed" or row["id"] in active:
            continue
        if now - row["state_at"] > max_age_s:
            if cx.fail(row["id"], 0, {"stop_reason": "lease_expired"}):
                cx.audit("dispatcher", "lease_expired", f"intent #{row['id']}")
                n += 1
    return n


def terminate_process(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            proc.kill()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait(timeout=5)
    except ProcessLookupError:
        pass


def process_job(job_id, stop_event=None):
    """One claimed attempt. Queue waiting consumes neither lease nor budget."""
    global current_proc, current_job_id, worker_heartbeat
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or job["state"] != "queued" or (stop_event and stop_event.is_set()):
            return
    proc = None
    capability = None
    run_dir = None
    receipt_ready = False
    recovery_error = None
    try:
        with jobs_lock:
            if job["state"] != "queued":
                return
            if not cx.claim(job["intent_id"]):
                job.update(state="failed", detail="intent is no longer open")
                return
            job.update(state="running", started_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        # Claim and its persistence are inside the failure cleanup boundary.
        save_jobs()
        run_dir = job_run_dir(job)
        run_dir.mkdir(parents=True, exist_ok=True)
        seed = cx.project(job["challenge_id"], job["meta"])
        _atomic(run_dir / "context_seed.json", seed)
        tier = job["tier"]
        with jobs_lock:
            if job["state"] == "cancelled":
                return
            capability = agent_broker.register(job, RUNS_DIR.resolve(), TIER_BUDGETS[tier] + 2)
        env = dict(os.environ)
        env.update({"LLM_API_KEY": llm_key(),
                    "LLM_MODEL": os.environ.get("LLM_MODEL", "deepseek-reasoner"),
                    "LLM_BASE_URL": os.environ.get("LLM_BASE_URL", "api.deepseek.com"),
                    "LLM_MAX_TOKENS": os.environ.get("LLM_MAX_TOKENS", "128000"),
                    "LLM_TIMEOUT": os.environ.get("LLM_TIMEOUT", "240"),
                    "LLM_REASONING_EFFORT": os.environ.get("LLM_REASONING_EFFORT", "high"),
                    "CTFY_PLATFORM_URL": PLATFORM, "CTFY_TOKEN": CTFY_TOKEN,
                    "CORTEX_COMPETITION": CID,
                    "CORTEX_JOB_ID": job_id,
                    "CORTEX_RUN_DIR": str(run_dir),
                    "CORTEX_AGENT_LOG": str(RUNS_DIR.resolve() / ".logs" / (job_id + "-agent.log")),
                    "CORTEX_AGENT_TOKEN": capability,
                    "CORTEX_AGENT_URL": os.environ.get("CORTEX_AGENT_URL", "http://gateway:8780"),
                    "CORTEX_VERIFIED_RESULT": str(RUNS_DIR.resolve() / ".verified" / (job_id + ".json")),
                    "CORTEX_INSTANCE_RECORD": str(RUNS_DIR.resolve() / ".instances" / (job_id + ".json")),
                    "CHAMPION_MAX_TURNS": str(TIER_BUDGETS[tier])})
        cmd = ["bash", SOLVE_ONE, job["challenge_id"], str(job["timeout"])]
        log_path = RUNS_DIR.resolve() / ".logs" / (job_id + "-launcher.log")
        log_path.parent.mkdir(exist_ok=True)
        with log_path.open("wb") as output:
            # Cancellation and launch share the same lock order.
            with proc_lock, jobs_lock:
                if job["state"] == "cancelled":
                    return
                if stop_event and stop_event.is_set():
                    job.update(state="interrupted", detail="gateway stopped before launch")
                    return
                proc = subprocess.Popen(cmd, stdout=output, stderr=subprocess.STDOUT,
                                        start_new_session=True, env=env, cwd=str(run_dir))
                current_proc, current_job_id = proc, job_id
            deadline = time.monotonic() + job["timeout"] + 300
            while True:
                worker_heartbeat = time.monotonic()
                try:
                    rc = proc.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("job exceeded execution deadline")
                    if shutil.disk_usage(run_dir).free < int(os.environ.get("CORTEX_MIN_FREE_BYTES", "1073741824")):
                        raise OSError("storage low; stopped current job")
                    if any(p.exists() and p.stat().st_size > 32 * 1024 * 1024 for p in (log_path, Path(env["CORTEX_AGENT_LOG"]))):
                        raise OSError("job log exceeded 32MB; stopped current job")
        with log_path.open("rb") as stream:
            stream.seek(max(0, log_path.stat().st_size - 65536))
            lines = stream.read().decode("utf-8", "replace").splitlines()
        from verify_result import finalize
        # Join the receipt writer before finalizing; no new requests after revoke.
        try:
            agent_broker.revoke(capability, wait=True)
        except BrokerError as exc:
            raise RecoveryRequired(str(exc)) from exc
        runtime_reconciliation = _reconcile_ctf_runtime(job, run_dir)
        try:
            result = finalize(RUNS_DIR.resolve() / ".verified" / (job_id + ".json"), run_dir / "result.json")
            receipt_ready = True
            result = verified_result(job)
        except FileNotFoundError:
            result = {"state": "no_result", "stop_reason": "verification_missing"}
        with jobs_lock:
            if job["state"] != "cancelled":
                job.update(runtime_reconciliation=runtime_reconciliation,
                           exit_code=rc, blackboard_digest=_digest_blackboard(run_dir),
                           log_tail=redact("\n".join(lines[-25:]), (TOKEN, CTFY_TOKEN, llm_key())))
                if _ctf_runtime_has_pending(run_dir, job.get("runtime_mode", "core")):
                    job.update(state="interrupted", result=result,
                               detail="CTF runtime operations still need reconciliation")
                else:
                    summary = cx.harvest(str(run_dir), job["challenge_id"], job["meta"],
                                         job["intent_id"], result)
                    domain_outcome = _ctf_domain_outcome(job, result, summary)
                    state = ("done" if summary["solved"] else "failed" if rc or summary["infra_failure"]
                             else "finished_unsolved")
                    job.update(state=state, result=result,
                               domain_outcome=domain_outcome,
                               finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    except Exception as exc:
        try:
            terminate_process(proc)
        except Exception as stop_exc:
            print("[gateway] process termination:", redact(str(stop_exc)), flush=True)
        recovery_error = exc if isinstance(exc, RecoveryRequired) else None
        if recovery_error is None:
            try:
                agent_broker.revoke(capability, wait=True)
            except BrokerError as drain_exc:
                recovery_error = drain_exc
        runtime_reconciliation = {"state": "not_applicable", "reconciled": [], "pending": []}
        if recovery_error is None and run_dir is not None:
            runtime_reconciliation = _reconcile_ctf_runtime(job, run_dir)
        with jobs_lock:
            if job["state"] != "cancelled":
                job["detail"] = redact(str(exc), (TOKEN, CTFY_TOKEN, llm_key()))[:200]
                job["runtime_reconciliation"] = runtime_reconciliation
                receipt_path = RUNS_DIR.resolve() / ".verified" / (job_id + ".json")
                # A verified answer survives launcher deadlines, disk pressure,
                # log limits, and errors after the platform accepted submission.
                if recovery_error is None and run_dir is not None and receipt_path.exists():
                    try:
                        if receipt_ready:
                            # Harvest may already have committed before ancillary
                            # diagnostics failed; its stored summary is idempotent.
                            result = verified_result(job)
                        else:
                            from verify_result import finalize
                            result = finalize(receipt_path, run_dir / "result.json")
                            result.update(state="launch_failed", stop_reason="execution_error")
                            atomic_json(receipt_path, result)
                            result = verified_result(job)
                        if _ctf_runtime_has_pending(run_dir, job.get("runtime_mode", "core")):
                            job.update(state="interrupted", result=result,
                                       detail="CTF runtime operations still need reconciliation")
                        else:
                            summary = cx.harvest(str(run_dir), job["challenge_id"], job["meta"],
                                                 job["intent_id"], result)
                            domain_outcome = _ctf_domain_outcome(job, result, summary)
                            job.update(state="done" if summary["solved"] else "failed", result=result,
                                       domain_outcome=domain_outcome)
                    except Exception as harvest_exc:
                        recovery_error = harvest_exc
                elif recovery_error is None:
                    if (run_dir is not None and
                            _ctf_runtime_has_pending(run_dir, job.get("runtime_mode", "core"))):
                        job.update(state="interrupted",
                                   detail="CTF runtime operations still need reconciliation")
                    else:
                        job["state"] = "failed"
                        fail_intent(job["intent_id"], "execution_error")
                if recovery_error is not None:
                    job.update(state="interrupted", detail="recovery pending: " +
                               redact(str(recovery_error), (TOKEN, CTFY_TOKEN, llm_key()))[:160])
        if recovery_error is not None:
            # A late receipt must finish before cleanup/new attempts can run.
            # Main drains HTTP writers, then restart reconciles the claimed intent.
            raise RecoveryRequired(str(recovery_error)) from exc
    finally:
        agent_broker.revoke(capability)
        with jobs_lock:
            job["finished_ts"] = time.time()
            job.setdefault("finished_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
        with proc_lock:
            current_proc = None
            current_job_id = None
        try:
            save_jobs()
        except Exception as save_exc:
            if recovery_error is not None:
                raise RecoveryRequired("recovery pending; state persistence failed") from save_exc
            raise


def prune_history(now=None):
    """Expire artifacts from terminal attempts only; keep the SQLite evidence graph."""
    global worker_heartbeat
    now = time.time() if now is None else now
    days = max(1, int(os.getenv("CORTEX_RETENTION_DAYS", "14")))
    maximum = max(100, int(os.getenv("CORTEX_HISTORY_LIMIT", "2000")))
    expired = []
    with jobs_lock:
        for jid, job in list(jobs.items()):
            if job.get("state") in {"running", "queued", "interrupted"}:
                continue
            timestamp = job.get("finished_ts")
            if timestamp is None:
                try: timestamp = datetime.fromisoformat(job.get("finished_at") or job.get("created_at")).timestamp()
                except (ValueError, TypeError): continue
            if now - timestamp > days * 86400:
                expired.append((timestamp, jid, copy.deepcopy(job)))
    for _, jid, job in sorted(expired):
        worker_heartbeat = time.monotonic()
        # A pending instance journal must remain recoverable, even after expiry.
        if (RUNS_DIR / ".instances" / (jid + ".json")).exists():
            continue
        try:
            path = RUNS_DIR / job["challenge_id"] / jid
            expected = RUNS_DIR.resolve() / job["challenge_id"] / jid
            if not valid_id(jid) or not valid_id(job["challenge_id"]) or path.is_symlink() or path.resolve() != expected:
                raise ValueError("refusing retention outside a canonical attempt directory")
            if path.is_dir():
                shutil.rmtree(path)
            (RUNS_DIR / ".verified" / (jid + ".json")).unlink(missing_ok=True)
            for suffix in ("-agent.log", "-launcher.log"):
                (RUNS_DIR / ".logs" / (jid + suffix)).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            error = redact(str(exc), (TOKEN, CTFY_TOKEN, llm_key()))[:200]
            with jobs_lock:
                if jid in jobs:
                    jobs[jid]["artifact_cleanup_error"] = error
                    jobs[jid].pop("artifacts_expired", None)
            print("[gateway] artifact cleanup pending:", jid, error, flush=True)
            continue
        with jobs_lock:
            if jid in jobs:
                jobs[jid]["artifacts_expired"] = True
                jobs[jid].pop("artifact_cleanup_error", None)
                jobs[jid].pop("log_tail", None)
                jobs[jid].pop("blackboard_digest", None)
                if len(jobs) > maximum:
                    del jobs[jid]
    if expired:
        save_jobs()


def worker(stop_event=None):
    global worker_heartbeat
    stop_event = stop_event or threading.Event()
    next_cleanup = 0.0
    next_instance_cleanup = 0.0
    instance_cleanup_pending = False
    while not stop_event.is_set():
        worker_heartbeat = time.monotonic()
        if worker_heartbeat >= next_cleanup:
            prune_history()
            next_cleanup = worker_heartbeat + 3600
        enforce_leases()
        if os.environ.get("CORTEX_RUNS_VOLUME") and time.monotonic() >= next_instance_cleanup:
            try:
                # Run on this same dispatcher thread, including when idle. A
                # launcher can leave a journal after its final cleanup fails;
                # waiting for another queued job would leak that paid instance.
                cleanup_instance_records()
                instance_cleanup_pending = False
                next_instance_cleanup = time.monotonic() + 30
            except Exception as exc:
                instance_cleanup_pending = True
                breaker.record(False)
                next_instance_cleanup = time.monotonic() + max(10, breaker.retry_in_s())
                print("[gateway] pending instance cleanup:",
                      redact(str(exc), (TOKEN, CTFY_TOKEN, llm_key())), flush=True)
        with queue_cv:
            if instance_cleanup_pending:
                queue_cv.wait(timeout=min(30, max(1, next_instance_cleanup - time.monotonic())))
                continue
            if not queue:
                queue_cv.wait(timeout=1)
                continue
            if not breaker.allow():
                queue_cv.wait(timeout=min(30, max(1, breaker.retry_in_s())))
                continue
            job_id = queue.pop(0)
        try:
            process_job(job_id, stop_event=stop_event)
        except RecoveryRequired:
            raise
        except Exception as exc:
            # Persistence failures must be visible without silently killing the worker.
            print("[gateway] worker error:", redact(str(exc), (TOKEN, CTFY_TOKEN, llm_key())), flush=True)
        finally:
            # Retry the just-finished launcher's cleanup before starting another
            # job or entering idle wait; no overlap with its active process.
            next_instance_cleanup = 0.0


def _digest_blackboard(run_dir: Path) -> dict:
    try:
        bb = read_artifact(run_dir / "blackboard.json")
    except Exception:
        return {}
    def records(key,maximum):
        value=bb.get(key)
        return [x for x in value if isinstance(x,dict)][:maximum] if isinstance(value,list) else []
    return {"findings": records("findings",20),
            "credentials": records("credentials",10),
            "failed_paths": records("failed_paths",5),
            "hints": records("hints",10),
            "trials": trial_records(bb.get("trials"))[:20]}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.rfile.close()
        self._input = DeadlineReader(self.connection, getattr(self.server, "header_timeout", 15))
        self.rfile = io.BufferedReader(self._input)

    def end_headers(self):
        # Reading a nearly exhausted deadline must not shorten the response
        # write timeout. One request per connection keeps input budgets scoped.
        self.connection.settimeout(getattr(self.server, "response_timeout", 15))
        self.send_header("Connection", "close")
        self.close_connection = True
        super().end_headers()

    def _reply(self, code, data):
        body = json.dumps(redact(data, (TOKEN, CTFY_TOKEN, llm_key())), ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authed(self):
        return bool(TOKEN) and secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {TOKEN}")

    def _body(self):
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) > 1 or self.headers.get_all("Transfer-Encoding"):
                return None
            length = lengths[0].strip() if lengths else "0"
            if not re.fullmatch(r"[0-9]+", length):
                return None
            n = int(length)
            limit = 8 * 1024 * 1024 if self.path == "/execute" else 1024 * 1024
            if n > limit:
                return None
            self._input.deadline = time.monotonic() + getattr(self.server, "body_timeout", 30)
            raw = self.rfile.read(n)
            if len(raw) != n:
                return None
            return json.loads(raw or b"{}")
        except TimeoutError as exc:
            raise RequestReadTimeout("request_body_timeout") from exc
        except (ValueError, OSError):
            return None

    def do_GET(self):
        if not self._authed():
            return self._reply(401, {"error": "bad_token"})
        if self.path == "/health":
            # Import after gateway.env is loaded, sharing the exact image used
            # by /execute rather than another independently parsed default.
            from brain.aovs.sandbox import IMAGE as sandbox_image
            def available(name):
                try:
                    return subprocess.run(["docker", "image", "inspect", name],
                                          capture_output=True, timeout=2).returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    return False
            has_image = available(CHAMPION_IMAGE)
            has_sandbox = has_image if sandbox_image == CHAMPION_IMAGE else available(sandbox_image)
            worker = getattr(self.server, "worker", None)
            worker_ready = (time.monotonic() - worker_heartbeat < 90
                            and (worker is None or worker.is_alive())
                            and not getattr(self.server, "closing", False))
            with jobs_lock:
                running = sum(1 for j in jobs.values() if j["state"] == "running")
            return self._reply(200, {
                "ok": has_image and has_sandbox and worker_ready,
                "image": has_image, "sandbox_image": has_sandbox, "jobs_total": len(jobs),
                "running": running, "queued": len(queue),
                "graph": cx.metrics_snapshot()["gauges"],
                "breaker": {"state": breaker.state, "retry_in_s": round(breaker.retry_in_s(), 1)},
                "identity": {"pid": os.getpid(),
                             "code": CODE_FINGERPRINT[:8],
                             "runs_dir": str(RUNS_DIR)}})
        if self.path == "/metrics":                       # S7：令牌门内
            m = cx.metrics_snapshot()
            lines = []
            for k, v in m["counters"].items():
                lines.append(f"cortex_{k} {v}")
            lines.append(f"cortex_breaker {0 if breaker.state == 'closed' else 1}")
            lines.append(f"cortex_lessons_active "
                         f"{sum(1 for l in cx.lessons() if cx.pheromone(l) >= 0.3)}")
            body = ("\n".join(lines) + "\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/jobs":
            with jobs_lock:
                recent=list(jobs.values())[-200:]
                keys=("id","challenge_id","state","tier","timeout","intent_id",
                      "created_at","finished_at","artifacts_expired","domain_outcome")
                return self._reply(200, {"jobs": [{k:j[k] for k in keys if k in j} for j in reversed(recent)],
                                         "total":len(jobs),"limit":200})
        parsed_path = urlsplit(self.path)
        if parsed_path.path == "/request-status":
            params = parse_qs(parsed_path.query, keep_blank_values=True)
            request_ids = params.get("request_id", [])
            if (set(params) != {"request_id"} or len(request_ids) != 1
                    or not _valid_request_id(request_ids[0])):
                return self._reply(400, {"error": "bad_request_id"})
            request_id = request_ids[0]
            with jobs_lock:
                job = next((item for item in jobs.values()
                            if request_id in item.get("request_fingerprints", {})), None)
                if job is None:
                    return self._reply(404, {"error": "no_request"})
                response = {
                    "request_id": request_id,
                    "job_id": job["id"],
                    "challenge_id": job["challenge_id"],
                    "intent_id": job["intent_id"],
                    "state": job["state"],
                }
                if isinstance(job.get("domain_outcome"), dict):
                    response["domain_outcome"] = job["domain_outcome"]
                for name in ("created_at", "started_at", "finished_at"):
                    if name in job:
                        response[name] = job[name]
                from agent_runtime.request_status import from_gateway_job
                response["request_status"] = from_gateway_job(request_id, job).to_dict()
            return self._reply(200, response)
        if self.path == "/list":
            # §4.1 指挥官特征喂送：lesson_hits / expected_tier / anomaly_pending
            try:
                data = platform_call(
                    "GET", f"/api/v1/challenges?competition_id={CID}&limit=200")
            except Exception as exc:
                return self._reply(502, {"error": "platform_unreachable",
                                         "detail": str(exc)[:150]})
            out = []
            # §2.5 裁决落地：本地图谱是 solved 记忆的权威（平台 my_fully_solved 会漂移——
            # 2026-11-05 实证：平台显示 0 与账号 159 矛盾）；本地 platform-correct 事实优先。
            local_solved = {s["challenge_id"] for s in cx.solved_challenges(None)}
            for c in data.get("items", []):
                meta = {"category": c.get("category"), "tags": c.get("tags") or [],
                        "description": (c.get("description") or "")[:500]}
                hits = sum(cx.pheromone(l) for l in cx.matching_lessons(meta))
                intents = cx.intents(c.get("id", ""))
                tier = max((i["tier"] for i in intents), default=0)
                anomaly = bool(cx.facts(c.get("id", ""), "anomaly"))
                solved_local = c.get("id") in local_solved
                out.append({"id": c.get("id"), "name": c.get("name"),
                            "category": c.get("category"),
                            "difficulty": c.get("difficulty"),
                            "solves_count": c.get("solves_count"),
                            "my_fully_solved": bool(c.get("my_fully_solved")) or solved_local,
                            "solved_local": solved_local,
                            "lesson_hits": round(hits, 3),
                            "expected_tier": tier,
                            "anomaly_pending": anomaly})
            def bucket(r):
                s = r.get("solves_count") or 0
                return 0 if s >= 20 else 1 if s >= 10 else 2 if s >= 5 else 3
            unsolved = [r for r in out if not r["my_fully_solved"]]
            unsolved.sort(key=lambda r: (not r["anomaly_pending"], -r["lesson_hits"],
                                         bucket(r)))
            return self._reply(200, {"challenges": out,
                                     "next": [r["id"] for r in unsolved[:10]],
                                     "unsolved_total": len(unsolved),
                                     "note": "排序键=(anomaly★, lesson_hits, solves桶)；solved_local 为本地图谱权威；最终选择权在指挥官"})
        if self.path == "/knowledge":
            return self._reply(200, {
                "lessons": [{"pattern": l["pattern"], "worked": l["worked"],
                             "confidence": round(cx.confidence(l), 2),
                             "source": l["source"], "assigned": l["assignment_mechanism"],
                             "sample": l["sample_count"]} for l in cx.lessons()],
                "facts_summary": cx.metrics_snapshot()["gauges"]})
        if self.path.startswith("/graph/"):
            chal = self.path[len("/graph/"):]
            if not valid_id(chal):
                return self._reply(400, {"error": "bad_challenge_id"})
            return self._reply(200, {
                "facts": [{k: f[k] for k in ("id", "type", "provenance", "data", "supersedes")}
                          for f in cx.facts(chal)],
                "intents": [{k: i[k] for k in ("id", "tier", "state", "budget_used")}
                            for i in cx.intents(chal)],
                "solved": cx.solved_challenges("")})
        if self.path.startswith("/jobs/"):
            jid = self.path.rsplit("/", 1)[-1]
            with jobs_lock:
                job = jobs.get(jid)
            return self._reply(200 if job else 404, job or {"error": "no_job"})
        return self._reply(404, {"error": "no_path"})

    def do_POST(self):
        try:
            return self._dispatch_post()
        except RequestReadTimeout as exc:
            return self._reply(408, {"error": str(exc)})

    def _dispatch_post(self):
        if getattr(self.server, "closing", False):
            return self._reply(503, {"error": "gateway_shutting_down"})
        if self.path in {"/agent/llm", "/agent/submit"}:
            capability = self.headers.get("Authorization", "").removeprefix("Bearer ")
            payload = self._body()
            try:
                result = agent_broker.handle(capability, self.path.rsplit("/", 1)[-1], payload, platform_call, llm_key)
                return self._reply(200, result)
            except BrokerError as exc:
                return self._reply(exc.status, {"error": str(exc)})
            except Exception as exc:
                return self._reply(502, {"error": redact(str(exc), (TOKEN, CTFY_TOKEN, llm_key(), capability))[:200]})
        if not self._authed():
            return self._reply(401, {"error": "bad_token"})
        if self.path == "/execute":
            payload = self._body()
            if not isinstance(payload, dict):
                return self._reply(400, {"error": "bad_json"})
            if not execution_slots.acquire(blocking=False):
                return self._reply(429, {"error": "execution_capacity"})
            try:
                from execution_gateway import execute
                return self._reply(200, execute(payload))
            except (ValueError, TypeError, KeyError) as exc:
                return self._reply(400, {"error": str(exc)})
            except AppError as exc:
                return self._reply(exc.status, {"error": str(exc), "code": exc.code})
            except Exception as exc:
                return self._reply(503, {"error": str(exc)})
            finally:
                execution_slots.release()
        if self.path == "/solve":
            payload = self._body()
            if not isinstance(payload, dict):
                return self._reply(400, {"error": "bad_json"})
            runtime_mode = os.environ.get("CHAMPION_RUNTIME", "core")
            if runtime_mode == "v2":
                return self._reply(503, {"error": "runtime_v2_retired",
                                         "detail": "CHAMPION_RUNTIME=v2 已裁撤，请使用默认 core 模式。"})
            if runtime_mode == "v1":
                return self._reply(503, {"error": "runtime_v1_retired",
                                         "detail": "CHAMPION_RUNTIME=v1 已裁撤，请使用默认 core 模式。"})
            if runtime_mode != "core":
                return self._reply(503, {"error": "invalid_champion_runtime"})
            chal = str(payload.get("challenge_id", ""))
            if not valid_id(chal):
                return self._reply(400, {"error": "bad_challenge_id"})
            tier = payload.get("tier", 0)
            if type(tier) is not int or not 0 <= tier <= 3:
                return self._reply(400, {"error": "bad_tier"})
            timeout = payload.get("timeout", TIER_TIMEOUTS[tier])
            if type(timeout) is not int or not 300 <= timeout <= 7200:
                return self._reply(400, {"error": "bad_timeout"})
            body_request_id = payload.get("request_id")
            header_request_id = self.headers.get("Idempotency-Key")
            if ("request_id" in payload and header_request_id is not None
                    and body_request_id != header_request_id):
                return self._reply(400, {"error": "conflicting_idempotency_keys"})
            request_id = header_request_id if header_request_id is not None else body_request_id
            if (("request_id" in payload or header_request_id is not None)
                    and not _valid_request_id(request_id)):
                return self._reply(400, {"error": "bad_request_id"})
            request_fingerprint = (_solve_request_fingerprint(chal, payload)
                                   if request_id is not None else "")
            if request_id is not None:
                existing_request = _idempotent_job_response(request_id, request_fingerprint)
                if existing_request is not None:
                    return self._reply(*existing_request)
            if shutil.disk_usage(RUNS_DIR).free < int(os.environ.get("CORTEX_MIN_FREE_BYTES", "1073741824")):
                return self._reply(507, {"error": "insufficient_storage"})
            if not breaker.allow():
                return self._reply(503, {"error": "breaker_open",
                                         "retry_in_s": round(breaker.retry_in_s(), 1)})
            try:
                meta = challenge_meta(chal)
            except Exception as exc:
                return self._reply(502, {"error": "platform_unreachable",
                                         "detail": str(exc)[:150]})
            try:
                required_questions(meta)
            except ValueError:
                return self._reply(502, {"error": "invalid_challenge_questions"})
            with jobs_lock:
                if request_id is not None:
                    existing_request = _idempotent_job_response(request_id, request_fingerprint)
                    if existing_request is not None:
                        return self._reply(*existing_request)
                existing = next((j for j in jobs.values() if j["challenge_id"] == chal
                                 and j["state"] in {"queued", "running", "interrupted"}), None)
                if existing:
                    if existing.get("tier") != tier or existing.get("timeout") != timeout:
                        return self._reply(409, {
                            "error": "active_job_conflict",
                            "job_id": existing["id"],
                            "state": existing["state"],
                        })
                    if request_id is not None:
                        request_fingerprints = existing.setdefault("request_fingerprints", {})
                        if len(request_fingerprints) >= MAX_REQUEST_KEYS_PER_JOB:
                            return self._reply(429, {"error": "job_idempotency_alias_limit"})
                        request_fingerprints[request_id] = request_fingerprint
                        try:
                            save_jobs()
                        except OSError:
                            request_fingerprints.pop(request_id, None)
                            return self._reply(503, {"error": "state_persistence_unavailable"})
                    return self._reply(200, {"job_id": existing["id"], "state": existing["state"],
                                             "intent_id": existing["intent_id"], "deduplicated": True})
                if sum(j["state"] in {"queued", "running", "interrupted"} for j in jobs.values()) >= 100:
                    return self._reply(429, {"error": "queue_full"})
                legal, why = cx.retry_legal(chal, meta)
                if not legal:
                    return self._reply(409, {"error": why})
                iid = cx.open_intent(chal, tier, TIER_BUDGETS[tier], cx.knowledge_version(chal, meta))
                jid = f"job-{int(time.time())}-{secrets.token_hex(6)}"
                jobs[jid] = {"id": jid, "challenge_id": chal, "state": "queued",
                             "tier": tier, "intent_id": iid, "meta": meta,
                             "runtime_mode": runtime_mode,
                             "request_fingerprints": ({request_id: request_fingerprint}
                                                       if request_id is not None else {}),
                             "domain_outcome": _ctf_domain_outcome(
                                 {"id": jid, "meta": meta}, None, {"solved": False}),
                             "timeout": timeout, "run_dir": str(RUNS_DIR.resolve() / chal / jid),
                             "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                try:
                    save_jobs()
                except OSError:
                    # Admission is not visible to other callers until it is durable.
                    jobs.pop(jid, None)
                    cx.cancel(iid)
                    return self._reply(503, {"error": "state_persistence_unavailable"})
                queue.append(jid)
                queue_cv.notify()
            return self._reply(200, {"job_id": jid, "intent_id": iid, "state": "queued",
                                     "tier": tier, "delta_k": why})
        reconcile_match = re.fullmatch(r"/jobs/([A-Za-z0-9._-]{1,120})/reconcile", self.path)
        if reconcile_match:
            if self._body() != {}:
                return self._reply(400, {"error": "bad_json"})
            code, result = _reconcile_interrupted_job(reconcile_match.group(1))
            return self._reply(code, result)
        if self.path in {"/curate", "/knowledge"}:
            payload = self._body()
            if not isinstance(payload, dict) or set(payload) - {"techniques", "credentials", "failed"}:
                return self._reply(400, {"error": "bad_knowledge_shape"})
            merged = 0
            for key, entries in payload.items():
                if not isinstance(entries, list) or len(entries) > 50 or any(not isinstance(e, dict) for e in entries):
                    return self._reply(400, {"error": "bad_knowledge_shape"})
                for entry in entries:
                    fields = ("pattern", "worked") if key == "techniques" else ("challenge", "approaches") if key == "failed" else ("challenge", "value")
                    if any(not isinstance(entry.get(f), str) or not entry[f].strip() for f in fields):
                        return self._reply(400, {"error": "bad_knowledge_entry", "required": fields})
                    if key != "techniques" and not valid_id(entry["challenge"]):
                        return self._reply(400, {"error": "bad_challenge_id"})
            for e in (payload.get("techniques") or [])[:50]:
                if isinstance(e, dict) and e.get("pattern") and e.get("worked"):
                    cx.upsert_lesson(str(e["pattern"]), str(e["worked"]), "curated",
                                     None, "model")
                    merged += 1
            for e in payload.get("failed", []):
                cx.add_fact(e["challenge"], "failed_approach", {"approaches": [e["approaches"][:300]]},
                            "model", supersedes=cx.chain_head_id(e["challenge"], "failed_approach"))
                merged += 1
            for e in payload.get("credentials", []):
                cx.add_fact(e["challenge"], "credential", {"value": e["value"][:200], "host": ""}, "model")
                merged += 1
            cx.audit("commander", "curate", json.dumps(payload, ensure_ascii=False)[:400])
            return self._reply(200, {"merged": merged})
        if self.path.startswith("/jobs/") and self.path.endswith("/cancel"):
            if not isinstance(self._body(), dict):
                return self._reply(400, {"error": "bad_json"})
            jid = self.path[len("/jobs/"):-len("/cancel")]
            with proc_lock, jobs_lock:
                proc, cur = current_proc, current_job_id
                job = jobs.get(jid)
                if not job:
                    return self._reply(404, {"error": "no_job"})
                if job["state"] not in ("queued", "running"):
                    return self._reply(409, {"error": "not_active"})
                if jid in queue:
                    queue.remove(jid)
                job["state"] = "cancelled"
                job["finished_ts"] = time.time()
                job["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                cx.cancel(job.get("intent_id", 0))
                agent_broker.revoke_job(jid)
            if jid == cur:
                terminate_process(proc)
            save_jobs()
            return self._reply(200, {"job_id": jid, "state": "cancelled"})
        return self._reply(404, {"error": "no_path"})

    def log_message(self, *a):
        pass


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    max_connections = 32
    header_timeout = 15
    body_timeout = 30
    response_timeout = 15
    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(self.max_connections)
        self.worker = None
        self.closing = False
        self.request_cv = threading.Condition()
        self.active_requests = 0
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        request.settimeout(self.header_timeout)
        if self.closing or not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        with self.request_cv:
            self.active_requests += 1
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            self._request_finished()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()
            self._request_finished()

    def _request_finished(self):
        with self.request_cv:
            self.active_requests -= 1
            self.request_cv.notify_all()

    def wait_for_requests(self, timeout):
        deadline = time.monotonic() + max(0, timeout)
        with self.request_cv:
            while self.active_requests:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.request_cv.wait(remaining)
        return True

    def service_actions(self):
        if self.worker and not self.worker.is_alive():
            raise RuntimeError("dispatcher worker stopped; exiting for Docker restart")
        if self.worker and time.monotonic() - worker_heartbeat > 90:
            raise RuntimeError("dispatcher worker stalled; exiting for Docker restart")


def main():
    global cx, TOKEN
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_lock = StateLock(STATE_DIR / "dispatcher.lock")
    server = None
    database = None
    thread = None
    thread_started = False
    recovered = False
    handlers = {}
    stop = threading.Event()
    try:
        if any((root / ".restore-in-progress").exists() for root in (STATE_DIR, RUNS_DIR)):
            raise RuntimeError("incomplete backup restore; complete the restore before starting gateway")
        # Bind before reconciliation so a port conflict cannot mutate persistent jobs.
        server = GatewayServer(("0.0.0.0", PORT), Handler)
        database = cx = Cortex(DB_PATH)
        TOKEN = get_token()
        if not RUNS_DIR.is_absolute():
            raise SystemExit(f"startup self-check: RUNS_DIR is not absolute: {RUNS_DIR!r}")
        try:
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            probe = RUNS_DIR / ".writable"
            probe.write_text("ok"); probe.unlink()
        except OSError as exc:
            raise SystemExit(f"startup self-check: RUNS_DIR is not writable: {exc}")
        PID_FILE.write_text(str(os.getpid()))
        load_jobs()
        if os.environ.get("CORTEX_RUNS_VOLUME"):
            cleanup_owned_resources()
        reconcile()
        recovered = True

        def shutdown(*_):
            server.closing = True
            server.worker = None
            stop.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        for signum in (signal.SIGTERM, signal.SIGINT):
            handlers[signum] = signal.signal(signum, shutdown)
        thread = threading.Thread(target=worker, args=(stop,), daemon=True)
        thread.start()
        thread_started = True
        server.worker = thread
        print(f"[cortex-gateway] 0.0.0.0:{PORT} db={DB_PATH} runs={RUNS_DIR} pid={os.getpid()}", flush=True)
        server.serve_forever(poll_interval=0.3)
    finally:
        stop.set()
        if server is not None:
            server.closing = True
            server.server_close()
        deadline = time.monotonic() + 65
        if thread_started:
            # Do not take worker-owned locks here: a stalled filesystem call may
            # hold them forever. Closing HTTP admission and the launch stop guard
            # prevent new work; existing writers must drain or exit together.
            acquired = proc_lock.acquire(timeout=1)
            try:
                proc = current_proc
            finally:
                if acquired:
                    proc_lock.release()
            try:
                terminate_process(proc)
            except Exception as exc:
                print("[gateway] shutdown termination:", redact(str(exc)), flush=True)
            thread.join(timeout=max(0, deadline - time.monotonic()))
        requests_done = server is None or server.wait_for_requests(max(0, deadline - time.monotonic()))
        if (thread_started and thread.is_alive()) or not requests_done:
            # A live worker/request can still write state. Only process exit may
            # release ownership; handing the lock to a second gateway is unsafe.
            print("[gateway] writers did not stop; forcing exit for safe recovery", flush=True)
            os._exit(1)
        try:
            if recovered:
                save_jobs()
        finally:
            try:
                if database is not None:
                    database.close()
            finally:
                state_lock.close()
                for signum, handler in handlers.items():
                    signal.signal(signum, handler)


if __name__ == "__main__":
    main()
