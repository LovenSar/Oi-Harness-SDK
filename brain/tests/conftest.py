"""Let brain tests import ``aovs`` and sibling helpers without a manual path."""
from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_BRAIN = _HERE.parent
for _path in (str(_BRAIN), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
