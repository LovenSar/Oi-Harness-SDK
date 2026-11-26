"""Print the synthetic acceptance report as JSON."""
from __future__ import annotations

import argparse
import json

from .manual_cases import manual_report
from .report import full_report, run_check
from .scenarios import blue_report, cases


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the synthetic offline acceptance checks.")
    subset = parser.add_mutually_exclusive_group()
    subset.add_argument("--manuals", action="store_true", help="run only the manual and index checks")
    subset.add_argument("--blue-only", action="store_true", help="run only the defensive evidence replay")
    parser.add_argument("--samples", type=int, default=11, metavar="N", help="timed samples per stage (5–100)")
    args = parser.parse_args()
    if not 5 <= args.samples <= 100:
        parser.error("--samples must be between 5 and 100")
    if args.manuals:
        report = run_check("manuals", manual_report)
    elif args.blue_only:
        report = run_check("blue_replay", lambda: blue_report(cases()))
    else:
        report = full_report(args.samples)
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
