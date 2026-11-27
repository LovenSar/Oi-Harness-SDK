"""Compatibility import. The implementation moved to ``oi_core.verifier``.

The CTF answer shapes (flag patterns, placeholder detection, multi-select
normalization, answer aliases) live in ``adapters.ctf.verifier`` and are
re-exported here so existing imports keep working.  New code should import
from those modules directly.
"""
from __future__ import annotations

from oi_core.verifier import (
    COMPLETION_LABELS,
    DECISION_STATUSES,
    LocalVerifier,
    ReproductionVerifier,
    VERIFIER_KINDS,
    Verifier,
    VerifierDecision,
    _local_expected,
    answer_error,
    completion_label,
    question_for,
    select_verifier,
)

from adapters.ctf.verifier import (
    FLAG_BODY_SHAPE,
    FLAG_PREFIX_RE,
    FLAG_SHAPE,
    PLACEHOLDER_VALUES,
    SUBMISSION_KEYS,
    CtfLocalVerifier,
    ctf_answers_match as _answers_match,
    multi_values as _multi_values,
    ctf_answers_match,
    is_placeholder_flag,
    iter_flag_candidates,
    multi_values,
    normalize_ctf_answer as normalize_answer,
    normalize_ctf_answer,
    submission_value,
)

__all__ = [
    "COMPLETION_LABELS",
    "DECISION_STATUSES",
    "LocalVerifier",
    "ReproductionVerifier",
    "SUBMISSION_KEYS",
    "VERIFIER_KINDS",
    "Verifier",
    "VerifierDecision",
    "CtfLocalVerifier",
    "_answers_match",
    "_local_expected",
    "_multi_values",
    "answer_error",
    "completion_label",
    "ctf_answers_match",
    "multi_values",
    "normalize_answer",
    "normalize_ctf_answer",
    "question_for",
    "select_verifier",
    "submission_value",
    "FLAG_BODY_SHAPE",
    "FLAG_PREFIX_RE",
    "FLAG_SHAPE",
    "PLACEHOLDER_VALUES",
    "is_placeholder_flag",
    "iter_flag_candidates",
]
