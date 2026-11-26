"""Platform-facing tools: submission orchestration and console configuration.

The submission tool only adapts arguments and orchestrates the existing
verifier/submission mechanics from ``ctf_submission``; shape validation,
normalization and receipt adjudication stay in the verifier layer (D39).
Credentials never live here: the post callable is a ``PlatformClient.api``
bound by the assembly layer.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

Post = Callable[..., Mapping[str, Any]]


def submit_flag(flag: Any, question_id: str = "", *, task: Mapping[str, Any],
                post: Post, state: Any, worker: bool,
                answer_shape_error: Callable[[Mapping[str, Any], str, Any], str | None],
                normalize: Callable[[Mapping[str, Any], str, Any], Any] | None,
                receipt_text: Callable[[Any, str, Any], str],
                instance_id: str, max_retry_delay: float | None,
                post_submit: Callable[..., Mapping[str, Any]] | None,
                cancel_event: Any = None, deadline: float | None = None) -> str:
    """Validate and submit one answer; adjudication belongs to the verifier."""
    questions = [str(q.get("id")) for q in task.get("questions", []) if q.get("id")]
    qid = (question_id or (questions[0] if questions else "flag")).strip()
    if questions and qid not in questions:
        return (f"Error: question_id {qid!r} is not in {questions}. "
                "Use one of those exact ids.")
    raw_answer = flag
    if isinstance(flag, str):
        flag = flag.strip()
    shape_error = answer_shape_error(task, qid, raw_answer)
    if shape_error:
        return shape_error
    if normalize is not None:
        flag = normalize(task, qid, raw_answer)
    if worker:
        return (f"Error: submit_flag is disabled in router worker mode. "
                f"Call record_answer with question_id={qid!r} and the exact answer; "
                "the Router verifies and submits it.")
    if not state.can_submit(qid):
        return (f"Error: question {qid!r} has no attempts remaining. "
                "Stop submitting it; record the answer in result.json.")
    if post_submit is None:
        return ("Error: submission is unavailable because the agent runtime "
                "is not installed.")
    receipt = post_submit(
        post, instance_id=instance_id, question_id=qid, answer=flag,
        cancel_event=cancel_event, deadline=deadline,
        max_retry_delay=max_retry_delay)
    return receipt_text(receipt, qid, state)


def _default_configure_competition(competition: str) -> Mapping[str, Any]:
    try:
        from local_chat_platform import configure_competition
    except ImportError as exc:
        raise RuntimeError(
            "platform configuration is only available in the local console") from exc
    return configure_competition(competition)


def configure_platform(tool_call: Mapping[str, Any], *, worker: bool,
                       configure_competition: Callable[[str], Mapping[str, Any]]
                       | None = None) -> str:
    """Point the local console at a competition; the token never enters context."""
    if worker:
        return "Error: platform configuration is not available in router worker mode."
    competition = str(tool_call.get("competition") or "").strip()
    if not competition:
        return "Error: competition is required."
    configure = configure_competition or _default_configure_competition
    try:
        result = configure(competition)
    except ValueError as exc:
        return f"Error: {exc}"
    except Exception as exc:  # the console owns the failure report
        return f"Error: platform configuration failed: {str(exc)[:200]}"
    settings = result.get("settings") or {}
    probe = result.get("probe") or {}
    launched = result.get("launched") or {}
    lines = [
        f"platform={settings.get('CTFY_PLATFORM_URL', '')}",
        f"competition={settings.get('CTFY_COMPETITION_ID', '')}",
        f"router={'started' if launched.get('ok') else 'not started: ' + str(launched.get('reason', 'unknown'))}",
    ]
    if probe.get("reason"):
        lines.append("token_check=" + str(probe.get("reason")))
    return "\n".join(lines)[:2000]
