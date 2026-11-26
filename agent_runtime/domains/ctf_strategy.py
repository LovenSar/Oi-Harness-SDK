"""Deterministic CTF strategy primitives shared by v1 and the core adapter."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

DEFAULT_EXPLORATION = 1.4


def uct_score(trial: Mapping[str, Any], total_turns: int, *,
              exploration: float = DEFAULT_EXPLORATION) -> float:
    confidence = float(trial.get("conf", 0.5))
    visits = max(1, int(trial.get("n", 0)))
    return confidence + exploration * math.sqrt(
        math.log(max(1, total_turns)) / visits)


def pick_technique(trials: Mapping[str, Mapping[str, Any]],
                   techniques: Sequence[Mapping[str, Any]], turn: int, *,
                   exploration: float = DEFAULT_EXPLORATION
                   ) -> tuple[Mapping[str, Any] | None, str]:
    """Unexplored techniques first, then the highest UCT score."""
    if not techniques:
        return None, "model"
    ranked = sorted(techniques, key=lambda item: -float(item.get("confidence", 0.3)))
    for technique in ranked:
        if technique.get("pattern") not in trials:
            return technique, "uct"
    best = max(techniques, key=lambda technique: uct_score(
        {**trials[str(technique.get("pattern"))],
         "conf": technique.get("confidence", 0.3)},
        turn, exploration=exploration))
    return best, "uct"


def record_trial(bb: dict, pattern: str, assigned: str, reward: float,
                 worked: str = "", *, save: Callable[[dict], None] | None = None) -> None:
    trial = bb["trials"].setdefault(pattern, {
        "n": 0, "reward": 0.0, "assigned": assigned, "worked": worked[:200]})
    trial["n"] += 1
    # Best observed signal is bounded; two partial signals are not a success.
    trial["reward"] = max(float(trial.get("reward", 0)), min(1.0, reward))
    trial["assigned"] = trial.get("assigned") or assigned
    if worked:
        trial["worked"] = worked[:200]
    if save is not None:
        save(bb)


def technique_hint(pattern: str | None) -> str:
    """The next-turn hint belongs to the policy, not to the loop."""
    if not pattern:
        return ""
    return (f"Next suggested technique: {pattern}. "
            "Declare the technique actually used in [TRIAL].")


def progress_signature(bb: Mapping[str, Any], answers: Mapping[str, Any],
                       solved: Sequence[str], notes_path: Path) -> tuple:
    """Evidence that can change between checkpoints; commands alone do not count."""
    board = bb if isinstance(bb, Mapping) else {}
    try:
        notes_digest = hashlib.sha256(Path(notes_path).read_bytes()).hexdigest()[:16]
    except OSError:
        notes_digest = ""
    return (
        len(answers), len(solved),
        len(board.get("findings") or []),
        len(board.get("credentials") or []),
        len(board.get("hints") or []),
        len(board.get("claims") or []),
        notes_digest,
    )
