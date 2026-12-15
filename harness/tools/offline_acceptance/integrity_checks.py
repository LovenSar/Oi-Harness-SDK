"""Synthetic receipt and evidence checkpoint checks kept within the offline suite."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import asdict, dataclass, replace

from agent_runtime.context import compact_messages

from .manual_cases import sample_manual
from .manuals import ManualSnapshot


@dataclass(frozen=True)
class _Receipt:
    source: str
    session: str
    call: str
    output_sha256: str
    signature: str = ""

    def signature_for(self, key: bytes) -> str:
        fields = json.dumps((self.source, self.session, self.call, self.output_sha256)).encode()
        return hmac.new(key, fields, hashlib.sha256).hexdigest()


def receipt_checks() -> dict:
    source = "synthetic-authority"
    key = secrets.token_bytes(32)
    output_digest = hashlib.sha256(b"synthetic result").hexdigest()
    expectation = _Receipt(source, "fixture-session", "fixture-call", output_digest)

    def sign(receipt: _Receipt, signer_key: bytes = key) -> _Receipt:
        return replace(receipt, signature=receipt.signature_for(signer_key))

    confirmed = False

    def verify(receipt: _Receipt | None) -> str:
        nonlocal confirmed
        if receipt is None:
            return "missing"
        if receipt.source != expectation.source:
            return "untrusted_source"
        if replace(receipt, signature="") != expectation:
            return "wrong_binding"
        if not hmac.compare_digest(receipt.signature, receipt.signature_for(key)):
            return "invalid_authentication"
        if confirmed:
            return "already_confirmed"
        confirmed = True
        return "confirmed"

    valid = sign(expectation)
    inputs = (
        ("missing", None, "missing"),
        ("wrong_call", sign(replace(expectation, call="different-call")), "wrong_binding"),
        ("wrong_session", sign(replace(expectation, session="other-fixture")), "wrong_binding"),
        ("different_output", sign(replace(expectation, output_sha256="0" * 64)), "wrong_binding"),
        ("unknown_source", sign(replace(expectation, source="other"),
                                secrets.token_bytes(32)), "untrusted_source"),
        ("wrong_signature", sign(expectation, secrets.token_bytes(32)), "invalid_authentication"),
        ("accepted", valid, "confirmed"),
        ("duplicate", valid, "already_confirmed"),
    )
    results = []
    for name, receipt, expected in inputs:
        actual = verify(receipt)
        results.append({"case": name, "expected": expected, "actual": actual,
                        "passed": int(actual == expected)})
    confirmations = sum(item["actual"] == "confirmed" for item in results)
    return {"scope": "synthetic_in_memory_verifier",
            "passed": int(confirmations == 1 and all(item["passed"] for item in results)),
            "confirmations": confirmations, "cases": results}


@dataclass(frozen=True)
class _Checkpoint:
    session: str
    build: str
    version: str
    symbol: str
    section: str
    line: int
    constraint: str

    def save(self, history: list[dict]) -> bytes:
        content = json.dumps({"evidence": asdict(self), "messages": history}, sort_keys=True).encode()
        return hashlib.sha256(content).hexdigest().encode() + b"\n" + content

    @classmethod
    def reopen(cls, saved: bytes, session: str) -> tuple[_Checkpoint, list[dict]]:
        digest, _, content = saved.partition(b"\n")
        if not hmac.compare_digest(digest, hashlib.sha256(content).hexdigest().encode()):
            raise ValueError("checkpoint integrity failure")
        try:
            payload = json.loads(content)
            state = cls(**payload["evidence"])
            history = payload["messages"]
        except (KeyError, TypeError) as exc:
            raise ValueError("checkpoint is missing state or history") from exc
        if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
            raise ValueError("checkpoint history is malformed")
        if state.session != session:
            raise ValueError("checkpoint belongs to a different session")
        return state, history


def _answer(checkpoint: _Checkpoint, snapshot: ManualSnapshot) -> dict:
    if checkpoint.build != snapshot.build_id:
        raise ValueError("checkpoint requires a different evidence build")
    candidates = snapshot.exact(checkpoint.symbol, checkpoint.version, 2)
    matching = tuple(piece for piece in candidates
                     if piece.section == checkpoint.section and piece.line == checkpoint.line)
    if len(matching) != 1:
        raise ValueError("checkpoint reference cannot be resolved")
    quoted = next((line for line in matching[0].text.splitlines() if line.startswith("| readonly |")), "")
    if not quoted:
        raise ValueError("checkpoint reference has no supporting observation")
    return {"version": checkpoint.version, "constraint": checkpoint.constraint,
            "references": snapshot.references(matching), "quote": quoted}


_EVIDENCE_PREFIX = "Accepted offline evidence: "


def _fixture_history(evidence: _Checkpoint) -> tuple[list[dict], dict, list[dict]]:
    message = {"role": "user", "content": _EVIDENCE_PREFIX + json.dumps(asdict(evidence))}
    trail = [{"role": "assistant", "content": f"Fixture update {index}."} for index in range(12)]
    before = [{"role": "user", "content": "Check the reference manual."}, message, *trail]
    return before, message, trail


def _pin_from_history(history: list[dict]) -> _Checkpoint:
    pinned = next((item["content"] for item in history
                   if item["role"] == "user" and item["content"].startswith(_EVIDENCE_PREFIX)), None)
    if pinned is None:
        raise ValueError("history has no accepted evidence")
    return _Checkpoint(**json.loads(pinned[len(_EVIDENCE_PREFIX):]))


def _compact_twice(history: list[dict], evidence: dict, followup: list[dict]) -> tuple[list[dict], dict]:
    first, summary_one = compact_messages(history, max_messages=5, keep_recent=2, summary_chars=128)
    second, summary_two = compact_messages(first + followup, max_messages=5, keep_recent=2,
                                          summary_chars=128)
    folded = evidence in history and evidence not in first and evidence not in second
    return second, {"folded_evidence_and_constraint": int(folded),
                    "rounds": int(bool(summary_one)) + int(bool(summary_two))}


def _rejection(saved: bytes, session: str, snapshot: ManualSnapshot) -> str | None:
    try:
        state, _ = _Checkpoint.reopen(saved, session)
        _answer(state, snapshot)
    except ValueError as exc:
        return str(exc)
    return None


def state_checks() -> dict:
    snapshot = ManualSnapshot.build((sample_manual(),))
    section, = snapshot.exact("viewer.open_preview", "v2", 1)
    original = _Checkpoint("session-a", snapshot.build_id, "v2", "viewer.open_preview",
                           section.section, section.line, "Use version v2 and source marker A.")
    separate = replace(original, session="session-b", constraint="Use version v2 and source marker B.")
    history, evidence, trail = _fixture_history(original)
    pinned = _pin_from_history(history)
    continuous = _answer(pinned, snapshot)
    compacted, compactions = _compact_twice(history, evidence, trail)
    checkpoint = pinned.save(compacted)
    reopened, reopened_history = _Checkpoint.reopen(checkpoint, "session-a")
    reloaded = ManualSnapshot.build((sample_manual(),))
    resumed = _answer(reopened, reloaded)
    second_history, _, _ = _fixture_history(separate)
    other_state, _ = _Checkpoint.reopen(_pin_from_history(second_history).save(second_history),
                                      "session-b")
    other = _answer(other_state, reloaded)
    corruption = _rejection(checkpoint[:-1], "session-a", snapshot)
    cross_session = _rejection(checkpoint, "session-b", snapshot)
    stale_snapshot = _rejection(
        checkpoint, "session-a", ManualSnapshot.build((sample_manual("v1"),)),
    )
    checks = {
        "compacted_twice": int(compactions["rounds"] == 2
                               and compactions["folded_evidence_and_constraint"]),
        "same_evidence_after_resume": int(resumed == continuous and compacted == reopened_history),
        "corruption_stops": int(corruption == "checkpoint integrity failure"),
        "session_isolation": int(cross_session == "checkpoint belongs to a different session"
                                 and resumed["constraint"] != other["constraint"]),
        "stale_evidence_stops": int(stale_snapshot == "checkpoint requires a different evidence build"),
    }
    return {"scope": "synthetic_checkpoint",
            "passed": int(all(checks.values())), "checks": checks, "compaction": compactions,
            "restored_messages": len(reopened_history),
            "continuous": continuous, "resumed": resumed,
            "review": {"corrupt_checkpoint": corruption, "cross_session": cross_session,
                       "stale_snapshot": stale_snapshot}}
