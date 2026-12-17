"""CLI for the CTF router.

Without a platform base URL and token the command runs in dry-run mode and
never touches the network. Real mode needs an explicit worker command so the
production wiring stays a configuration decision rather than a hidden default.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from oi_core.orchestration import MailboxStore

from adapters.ctf.ctf_router.board import RouterBoard, redact_event_payload
from adapters.ctf.ctf_router.capacity import (
    CapacityDecision, resolve_worker_capacity,
)
from adapters.ctf.ctf_router.commander import Commander, CommanderConfig
from adapters.ctf.ctf_router.contracts import (
    DEFAULT_WORKER_SLOTS, MAX_ACTIVE_LEASES, MAX_WORKER_SLOTS, RouterError,
)
from adapters.ctf.ctf_router.ctfy import CtfyPlatformClient
from adapters.ctf.ctf_router.import_session import import_sessions
from adapters.ctf.ctf_router.platform import PlatformClient, PlatformError
from adapters.ctf.ctf_router.reviewer import Reviewer, ReviewerConfig
from adapters.ctf.ctf_router.scheduler import Scheduler
from adapters.ctf.ctf_router.submission import (
    ExternalCommandSubmissionAdapter, validate_submission_command_argv,
)
from adapters.ctf.ctf_router.supervisor import RouterSupervisor
from adapters.ctf.ctf_router.verifier import FlagVerifier
from adapters.ctf.ctf_router.worker import CommandWorker

DEFAULT_DB = "ctf_router.sqlite3"
DEFAULT_TOKEN_ENV = "BENCHMARK_TOKEN"
CTFY_TOKEN_ENV = "CTFY_TOKEN"
API_STYLE_AUTO = "auto"
API_STYLE_LEGACY = "legacy"
API_STYLE_CTFY = "ctfy"
API_STYLES = (API_STYLE_AUTO, API_STYLE_LEGACY, API_STYLE_CTFY)
CTFY_HOST = "ctfy.io"
DEFAULT_WORKERS = DEFAULT_WORKER_SLOTS
DEFAULT_ACTIVE_SLOTS = MAX_ACTIVE_LEASES
DEFAULT_TICK_SECONDS = 2.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m adapters.ctf.ctf_router",
        description="Route CTF challenges across workers under a configurable "
                    "active-lease limit.")
    parser.add_argument(
        "--db", default=os.environ.get("CTF_ROUTER_DB", DEFAULT_DB),
        help="SQLite board path (default: %(default)s)")
    parser.add_argument(
        "--status", default=os.environ.get("CTF_ROUTER_STATUS", ""),
        help=("JSON status snapshot for the local web console; default is "
              "router_status.json beside --db"))
    parser.add_argument(
        "--platform-base",
        default=(os.environ.get("BENCHMARK_BASE_URL")
                 or os.environ.get("CTFY_PLATFORM_URL") or ""),
        help="benchmark base URL; missing credentials imply --dry-run")
    parser.add_argument(
        "--api-style", choices=API_STYLES, default=API_STYLE_AUTO,
        help=("platform API variant; auto picks ctfy for a ctfy.io host or "
              "when --competition-id is set, legacy otherwise "
              "(default: %(default)s)"))
    parser.add_argument(
        "--competition-id",
        default=os.environ.get("CTFY_COMPETITION_ID", ""),
        help="ctfy.io competition id (default: CTFY_COMPETITION_ID)")
    parser.add_argument(
        "--token-env", default=None,
        help=("environment variable holding the platform token; defaults to "
              "CTFY_TOKEN for ctfy and BENCHMARK_TOKEN for legacy"))
    parser.add_argument(
        "--list-remote", action="store_true",
        help=("list remote challenges once and exit; never starts an instance "
              "or submits a flag"))
    parser.add_argument(
        "--only", default=os.environ.get("CTF_ROUTER_ONLY", ""),
        help=("comma-separated challenge ids to schedule; empty schedules all; "
              "list-remote also filters to this set"))
    parser.add_argument(
        "--seed-session", action="append", default=[],
        help=("single-agent session directory to import before the first tick; "
              "may be repeated; only structured facts/dossiers are imported"))
    parser.add_argument(
        "--workers", type=_worker_count_arg, default=0,
        help=("local Worker count: 0 automatically sizes from logical CPUs and "
              f"available memory; explicit range is 1..{MAX_WORKER_SLOTS} "
              "(default: auto; safety cap: 64)"))
    parser.add_argument(
        "--active-slots", type=int, default=DEFAULT_ACTIVE_SLOTS,
        help="platform active-instance slots (default: %(default)s)")
    parser.add_argument(
        "--tick", type=float, default=DEFAULT_TICK_SECONDS,
        help="seconds between router ticks (default: %(default)s)")
    parser.add_argument(
        "--worker-timeout", type=float, default=None,
        help=("hard wall-clock seconds per worker; overrides the median-derived "
              "task budget when set (for example 1800 for hard challenges)"))
    parser.add_argument(
        "--budget-scale", type=float, default=1.0,
        help=("multiply the difficulty budget and stall threshold; use 6 for a "
              "long-session commander profile (default: %(default)s)"))
    parser.add_argument(
        "--max-multiflag-leases", type=int,
        default=os.environ.get("CTF_ROUTER_MAX_MULTIFLAG_LEASES", "1"),
        help=("maximum concurrent multi-flag challenge leases "
              "(default: %(default)s)"))
    parser.add_argument(
        "--priority-fill", action="store_true",
        default=(os.environ.get("CTF_ROUTER_PRIORITY_FILL", "").strip().lower()
                 in {"1", "true", "yes", "on"}),
        help=("fill slots by points/expected-second priority instead of the "
              "easy single-flag opening order"))
    parser.add_argument(
        "--commander", action="store_true",
        help=("ask the model for bounded router advice on continue/extend/"
              "handoff/park; close and verify stay rule-owned"))
    parser.add_argument(
        "--commander-interval", type=float, default=60.0,
        help="seconds between commander requests (default: %(default)s)")
    parser.add_argument(
        "--reviewer", action="store_true",
        help=("periodically audit the whole board and the shared memory; "
              "only reverify_fact is applied, other actions are suggestions"))
    parser.add_argument(
        "--reviewer-interval", type=float, default=600.0,
        help="seconds between reviewer audits (default: %(default)s)")
    parser.add_argument(
        "--duration", type=float, default=None,
        help="stop after this many seconds; default runs until interrupted")
    parser.add_argument(
        "--keep-containers", action="store_true",
        help="leave active platform instances running when the router exits")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="print local state and exit without any platform request")
    parser.add_argument(
        "--work-root", default="work",
        help="parent directory for per-challenge worker directories")
    parser.add_argument(
        "--command", default=os.environ.get("CTF_ROUTER_WORKER_COMMAND", ""),
        help=("worker command with {work_dir}, {challenge_code}, {worker_id}, "
              "{intent_id}, and {task_json} placeholders; required in real mode"))
    parser.add_argument(
        "--submission-command",
        default=os.environ.get("CTF_ROUTER_SUBMISSION_COMMAND", ""),
        help=("optional JSON argv for a Router-side submission adapter; the "
              "command receives the protocol JSON on stdin and never uses a shell"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    style = _resolve_api_style(args)
    token_env = _resolve_token_env(args, style)
    competition_id = str(getattr(args, "competition_id", "") or "").strip()
    if style == API_STYLE_CTFY and not competition_id:
        _print({
            "error": "ctfy mode requires --competition-id or CTFY_COMPETITION_ID",
            "api_style": style,
        })
        return 2
    token = str(os.environ.get(token_env, "") or "").strip()
    try:
        submission_argv = _parse_submission_command(args.submission_command)
    except ValueError as exc:
        _print({"error": redact_event_payload(
            str(exc), secrets=(token,) if token else ())})
        return 2
    setattr(args, "_submission_argv", submission_argv)
    board = None
    try:
        if args.list_remote and not args.dry_run:
            return _run_list_remote(args, token, style, token_env)
        board = RouterBoard(
            args.db, lease_limit=args.active_slots,
            redaction_secrets=(token,) if token else ())
        dry_run = bool(args.dry_run or not args.platform_base or not token)
        if dry_run:
            _print(_dry_run_summary(board, args, token_present=bool(token),
                                    token_env=token_env, api_style=style))
            return 0
        if not str(args.command or "").strip():
            _print({
                "error": "real mode requires --command or CTF_ROUTER_WORKER_COMMAND",
                "hint": "use --dry-run to inspect local board state without the platform",
            })
            return 2
        _print(_run_router(board, args, token))
        return 0
    except KeyboardInterrupt:
        _print({"stopped": "interrupted"})
        return 130
    except (ValueError, OSError, RouterError, PlatformError) as exc:
        _print({"error": redact_event_payload(
            str(exc)[:300], secrets=(token,) if token else ())})
        return 2
    finally:
        if board is not None:
            board.close()


def _resolve_api_style(args) -> str:
    style = str(getattr(args, "api_style", "") or API_STYLE_AUTO).strip().lower()
    if style in {API_STYLE_LEGACY, API_STYLE_CTFY}:
        return style
    if str(getattr(args, "competition_id", "") or "").strip():
        return API_STYLE_CTFY
    host = _hostname(getattr(args, "platform_base", ""))
    if host == CTFY_HOST or host.endswith("." + CTFY_HOST):
        return API_STYLE_CTFY
    return API_STYLE_LEGACY


def _resolve_token_env(args, style: str) -> str:
    explicit = str(getattr(args, "token_env", "") or "").strip()
    if explicit:
        return explicit
    return CTFY_TOKEN_ENV if style == API_STYLE_CTFY else DEFAULT_TOKEN_ENV


def _hostname(base_url: str) -> str:
    try:
        return str(urlsplit(str(base_url or "")).hostname or "").lower()
    except ValueError:
        return ""


class _OnlyChallenges:
    """Filter a platform client to an explicit challenge set."""

    def __init__(self, inner, codes: set[str]):
        self._inner = inner
        self._codes = frozenset(codes)

    def list_challenges(self):
        return [challenge for challenge in self._inner.list_challenges()
                if challenge.code in self._codes]

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _only_codes(value: str) -> set[str]:
    return {item.strip() for item in str(value or "").split(",") if item.strip()}


def _worker_count_arg(value: str) -> int:
    try:
        workers = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("workers must be 0 or an integer in 1..64") from None
    if not 0 <= workers <= MAX_WORKER_SLOTS:
        raise argparse.ArgumentTypeError("workers must be 0 or an integer in 1..64")
    return workers


def _capacity_decision(args) -> CapacityDecision:
    decision = getattr(args, "_worker_capacity_decision", None)
    if isinstance(decision, CapacityDecision):
        return decision
    requested = getattr(args, "workers", 0)
    decision = resolve_worker_capacity(requested)
    setattr(args, "_worker_capacity_decision", decision)
    return decision


def _effective_workers(args) -> int:
    return _capacity_decision(args).effective


def _build_platform(args, token: str):
    """Build the selected platform client; the token is never logged."""
    if _resolve_api_style(args) == API_STYLE_CTFY:
        platform = CtfyPlatformClient(
            args.platform_base, token,
            str(getattr(args, "competition_id", "") or "").strip(),
            timeout=15.0, retry_attempts=2)
    else:
        platform = PlatformClient(args.platform_base, token)
    only = _only_codes(getattr(args, "only", ""))
    return _OnlyChallenges(platform, only) if only else platform


def _run_list_remote(args, token: str, style: str, token_env: str) -> int:
    if not str(args.platform_base or "").strip() or not token:
        _print({
            "error": "list-remote requires a platform base and a token",
            "api_style": style,
            "token_env": token_env,
            "token_present": bool(token),
        })
        return 2
    platform = _build_platform(args, token)
    challenges = platform.list_challenges()
    _print({
        "mode": "list-remote",
        "api_style": style,
        "platform_base": platform.base_url,
        "competition_id": str(getattr(args, "competition_id", "") or "").strip(),
        "challenges": [
            {"id": challenge.code, "difficulty": challenge.difficulty,
             "flag_count": int(challenge.flag_count),
             "solved": int(challenge.correct_flags),
             "container_status": challenge.container_status}
            for challenge in sorted(challenges, key=lambda item: item.code)
        ],
    })
    return 0


def _run_router(board: RouterBoard, args, token: str) -> dict:
    if not hasattr(args, "_submission_argv"):
        setattr(args, "_submission_argv",
                _parse_submission_command(getattr(args, "submission_command", "")))
    seeded = import_sessions(board, args.seed_session) if args.seed_session else []
    capacity = _capacity_decision(args)
    effective_workers = capacity.effective
    scheduler = Scheduler(board, lease_limit=args.active_slots,
                          worker_slots=effective_workers,
                          budget_scale=args.budget_scale,
                          max_multiflag_leases=args.max_multiflag_leases,
                          automatic_opening=not args.priority_fill)
    style = _resolve_api_style(args)
    token_env = _resolve_token_env(args, style)
    platform = _build_platform(args, token)
    submission_adapter = None
    if not callable(getattr(platform, "submit_normalized", None)):
        submission_argv = getattr(args, "_submission_argv", ())
        if submission_argv:
            submission_adapter = ExternalCommandSubmissionAdapter(
                submission_argv, env=_submission_command_environment(
                    args, token, style=style, token_env=token_env))
    verifier = FlagVerifier(
        board, platform, submission_adapter=submission_adapter)
    executor = CommandWorker(
        args.command, work_root=args.work_root,
        platform_env=_worker_platform_environment(
            args, token, style=style, token_env=token_env))
    status_path = (args.status or
                   str(Path(args.db).with_name("router_status.json")))
    commander = None
    if args.commander:
        config = CommanderConfig.from_env()
        if config is None:
            raise ValueError(
                "commander requires LLM_BASE_URL, LLM_MODEL, and LLM_API_KEY")
        commander = Commander(config)
    reviewer = None
    if args.reviewer:
        review_config = ReviewerConfig.from_env()
        if review_config is None:
            raise ValueError(
                "reviewer requires CTF_REVIEWER_* or LLM_BASE_URL, "
                "LLM_MODEL, and LLM_API_KEY")
        reviewer = Reviewer(review_config)
    mailbox = None
    if str(board.path) != ":memory:":
        mailbox = MailboxStore(Path(board.path).with_name("mailbox.sqlite3"))
    try:
        supervisor = RouterSupervisor(
            board, scheduler, platform, verifier, executor,
            tick_seconds=args.tick, max_workers=effective_workers,
            active_slots=args.active_slots, work_root=args.work_root,
            worker_timeout_seconds=args.worker_timeout,
            status_path=status_path, keep_alive=True,
            commander=commander, commander_interval=args.commander_interval,
            reviewer=reviewer, reviewer_interval=args.reviewer_interval,
            worker_capacity=capacity,
            mailbox=mailbox,
            redaction_secrets=(token,) if token else ())

        def _request_stop(_signum, _frame):
            supervisor.stop()

        for name in ("SIGINT", "SIGTERM"):
            handler = getattr(signal, name, None)
            if handler is not None:
                try:
                    signal.signal(handler, _request_stop)
                except (OSError, ValueError):
                    pass
        try:
            result = supervisor.run(duration=args.duration)
        finally:
            supervisor.shutdown(close_containers=not args.keep_containers)
    finally:
        if mailbox is not None:
            mailbox.close()
    result["db"] = str(board.path)
    result["platform"] = platform.base_url
    result["api_style"] = _resolve_api_style(args)
    result["worker_slots"] = effective_workers
    result["worker_auto_sizing"] = capacity.source == "auto"
    result["capacity_decision"] = capacity.to_dict()
    result["active_slots"] = args.active_slots
    result["max_multiflag_leases"] = args.max_multiflag_leases
    result["priority_fill"] = bool(args.priority_fill)
    result["status_path"] = str(status_path)
    result["seeded_sessions"] = seeded
    result["submission_transport"] = _submission_transport(args, style)
    result["submission_command_configured"] = bool(
        getattr(args, "_submission_argv", ()))
    return result


def _worker_platform_environment(args, token: str, *, style: str,
                                 token_env: str) -> dict[str, str]:
    """Give Workers the managed marker and credential names for exact purging."""
    base_env = ("CTFY_PLATFORM_URL" if style == API_STYLE_CTFY
                else "BENCHMARK_BASE_URL")
    return {
        "CTF_ROUTER_MANAGED_SUBMISSION": "1",
        "CTF_PLATFORM_TOKEN_ENV": str(token_env),
        "CTF_PLATFORM_BASE_ENV": base_env,
    }


def _submission_command_environment(args, token: str, *, style: str,
                                   token_env: str) -> dict[str, str]:
    allowed = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
        "HOME", "USERPROFILE", "LANG", "LC_ALL", "PYTHONIOENCODING", "PYTHONUTF8",
    }
    environment = {key: value for key, value in os.environ.items()
                   if key in allowed}
    base_env = ("CTFY_PLATFORM_URL" if style == API_STYLE_CTFY
                else "BENCHMARK_BASE_URL")
    base_url = str(getattr(args, "platform_base", "") or "").strip()
    if base_url:
        environment[base_env] = base_url
    if token:
        environment[str(token_env)] = str(token)
    environment.update({
        "CTF_PLATFORM_API_STYLE": style,
        "CTF_PLATFORM_BASE_ENV": base_env,
        "CTF_PLATFORM_TOKEN_ENV": str(token_env),
    })
    competition_id = str(getattr(args, "competition_id", "") or "").strip()
    if competition_id:
        environment["CTF_PLATFORM_COMPETITION_ID"] = competition_id
    document = str(os.environ.get("CTF_PLATFORM_DOC", "") or "").strip()
    if document:
        environment["CTF_PLATFORM_DOC"] = document
    return environment


def _parse_submission_command(value: str) -> tuple[str, ...]:
    raw = str(value or "").strip()
    if not raw:
        return ()
    try:
        parts = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("submission command must be a JSON argv array") from None
    if (not isinstance(parts, list) or not parts
            or any(not isinstance(part, str) or not part for part in parts)):
        raise ValueError("submission command must be a non-empty JSON argv array")
    validate_submission_command_argv(parts)
    return tuple(parts)


def _submission_transport(args, style: str) -> str:
    if style == API_STYLE_CTFY:
        return "ctfy_native"
    if getattr(args, "_submission_argv", ()):
        return "external_command"
    return "not_configured"


def _dry_run_summary(board: RouterBoard, args, *, token_present: bool,
                     token_env: str, api_style: str) -> dict:
    capacity = _capacity_decision(args)
    effective_workers = capacity.effective
    challenges = board.list_challenges()
    by_status = Counter(challenge.status for challenge in challenges)
    scheduler = Scheduler(board, lease_limit=args.active_slots,
                          worker_slots=effective_workers,
                          budget_scale=args.budget_scale,
                          max_multiflag_leases=args.max_multiflag_leases,
                          automatic_opening=not args.priority_fill)
    next_candidates = [challenge.code for challenge in
                       scheduler.next_candidates(limit=args.active_slots)]
    return {
        "mode": "dry-run",
        "reason": "explicit --dry-run" if args.dry_run else "missing platform credentials",
        "db": str(board.path),
        "api_style": api_style,
        "platform_base": args.platform_base,
        "token_env": token_env,
        "token_present": token_present,
        "submission_transport": _submission_transport(args, api_style),
        "submission_command_configured": bool(
            getattr(args, "_submission_argv", ())),
        "challenges": len(challenges),
        "by_status": dict(sorted(by_status.items())),
        "next_candidates": next_candidates,
        "worker_slots": effective_workers,
        "worker_auto_sizing": capacity.source == "auto",
        "capacity_decision": capacity.to_dict(),
        "active_slots": args.active_slots,
        "max_multiflag_leases": args.max_multiflag_leases,
        "priority_fill": bool(args.priority_fill),
        "tick_seconds": args.tick,
        "worker_timeout_seconds": args.worker_timeout,
        "work_root": str(Path(args.work_root)),
    }


def _print(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    raise SystemExit(main())
