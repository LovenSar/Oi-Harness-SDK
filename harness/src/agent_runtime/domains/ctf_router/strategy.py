"""Small Router mission templates for each challenge family.

The supervisor owns routing and resource decisions. This module gives each
worker one concise objective and technique label; the worker model still
chooses the actual commands and hypotheses. Keeping the mission small avoids
duplicating the challenge description and the worker's own reasoning.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ChallengePlan:
    challenge_code: str
    category: str
    mode: str
    objective: str
    technique: str
    success_signal: str

    def mission(self, attempt: int = 1) -> str:
        return (f"{self.objective} Success requires: {self.success_signal}")

    def technique_for(self, attempt: int = 1) -> str:
        return self.technique

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenge_code": self.challenge_code,
            "category": self.category, "mode": self.mode,
            "objective": self.objective,
            "technique": self.technique,
            "success_signal": self.success_signal,
        }


_TEMPLATES: dict[str, tuple[str, str, str]] = {
    "web": ("Map the web surface, identify the trust boundary, and reach the flag-bearing response.",
            "web-surface",
            "the platform accepts the exact response value or proof-of-exploitation."),
    "pwn": ("Identify the binary's input path, memory primitive, and control-flow target.",
            "pwn-binary",
            "the target returns the flag or the platform accepts the checker proof."),
    "reverse": ("Recover the flag from the local artifact without treating incidental strings as proof.",
                "reverse-static",
                "the platform accepts a value recovered from this challenge's artifact."),
    "crypto": ("Identify the primitive and parameters, then recover the plaintext or key.",
               "crypto-analysis",
               "the platform accepts a value produced by the recovered key or plaintext."),
    "forensics": ("Carve the relevant artifact and reconstruct the hidden object or value.",
                  "forensics-carve",
                  "the platform accepts the reconstructed value."),
    "misc": ("Identify the protocol or puzzle rule, then produce the required answer.",
             "misc-recon",
             "the platform accepts the exact answer."),
}


def build_plan(challenge_code: str, *, category: str = "",
               mode: str = "interactive", flag_count: int = 1,
               description: str = "") -> ChallengePlan:
    category = str(category or "").strip().lower()
    objective, technique, success = _TEMPLATES.get(category, _TEMPLATES["misc"])
    if int(flag_count) > 1:
        objective += f" This challenge has {int(flag_count)} answers; keep question ids distinct."
    if mode == "local":
        objective += " Work from the downloaded artifact; do not hold a live slot for this step."
    return ChallengePlan(
        challenge_code=str(challenge_code or ""), category=category or "misc",
        mode=str(mode or "interactive"), objective=objective,
        technique=technique, success_signal=success)


__all__ = ["ChallengePlan", "build_plan"]
