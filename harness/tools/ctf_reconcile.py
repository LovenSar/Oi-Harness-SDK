"""Inspect or safely resolve an interrupted local CTF core run."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SOURCE_ROOT = ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from agent_runtime.domains.ctf_reconciliation import (  # noqa: E402
    CTFReconciliationError, CTFReconciliationService, read_submission_history,
)
from agent_runtime.storage import RuntimeStoreError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or reconcile CTF core outcomes")
    parser.add_argument("action", choices=("list", "mark-not-executed", "check-platform"))
    parser.add_argument("--work", required=True, help="CTF work directory")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--call-id", default="")
    parser.add_argument("--evidence", default="",
                        help="brief evidence supporting the non-execution report")
    parser.add_argument("--actor", default=(os.environ.get("USERNAME")
                                               or os.environ.get("USER")
                                               or "local-user"))
    parser.add_argument("--confirm-not-executed", action="store_true",
                        help="confirm the original tool operation did not execute")
    parser.add_argument("--challenge-id", default="",
                        help="override challenge id when checking platform history")
    args = parser.parse_args(argv)

    service = CTFReconciliationService(args.work)
    try:
        if args.action == "list":
            report = {"pending": service.list_pending(), "automatic_replay": False}
        elif args.action == "mark-not-executed":
            if not args.run_id or not args.call_id or not args.evidence.strip():
                parser.error("mark-not-executed needs --run-id, --call-id, and --evidence")
            report = service.mark_not_executed(
                args.run_id, args.call_id, args.evidence, args.actor,
                confirmed=args.confirm_not_executed,
            )
        else:
            if not args.run_id or not args.call_id:
                parser.error("check-platform needs --run-id and --call-id")
            if not (os.environ.get("CORTEX_AGENT_URL")
                    or (os.environ.get("CTFY_PLATFORM_URL")
                        and os.environ.get("CTFY_TOKEN"))):
                raise CTFReconciliationError(
                    "platform history is unavailable: CTFY_PLATFORM_URL and "
                    "CTFY_TOKEN are not configured")
            challenge_id = args.challenge_id or _challenge_id(Path(args.work))
            if not challenge_id:
                parser.error("check-platform needs --challenge-id or task.json challenge.id")
            from adapters.ctf import champion_agent
            records = _read_submission_history(champion_agent.list_submissions, challenge_id)
            report = service.reconcile_platform_submission(args.run_id, args.call_id, records)
    except (CTFReconciliationError, RuntimeStoreError, OSError, ValueError) as exc:
        print(f"CTF reconciliation error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _challenge_id(work_dir: Path) -> str:
    try:
        task = json.loads((work_dir / "task.json").read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return ""
    challenge = task.get("challenge") if isinstance(task, dict) else None
    return str(challenge.get("id") or "") if isinstance(challenge, dict) else ""


def _read_submission_history(fetch, challenge_id: str) -> list[dict]:
    return read_submission_history(fetch, challenge_id)


if __name__ == "__main__":
    raise SystemExit(main())
