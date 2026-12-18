#!/usr/bin/env python3
"""Repository root launcher for the Oi web console.

    python main.py                 # start, open the browser, Ctrl+C to stop
    python main.py --check         # dependency check only
    python main.py --stop          # stop the running instance
    python main.py --status        # show whether an instance is running

Thin alias for ``harness/tools/cli.py``: every argument and behavior is
delegated to ``harness.tools.cli.main``.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.tools.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
