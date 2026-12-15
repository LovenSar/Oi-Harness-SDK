"""Persist platform receipts outside every solver mount; candidates cannot claim success."""
from oi_core.storage.atomic import atomic_json, read_artifact, valid_id


def required_questions(meta):
    """Return a complete validated question scope or reject unknown metadata."""
    questions = meta.get("questions") if isinstance(meta, dict) else None
    if (not isinstance(questions, list) or not questions
            or any(not isinstance(question, dict) or not valid_id(question.get("id"))
                   for question in questions)):
        raise ValueError("challenge questions are missing or invalid")
    question_ids = {question["id"] for question in questions}
    if len(question_ids) != len(questions):
        raise ValueError("challenge questions are missing or invalid")
    return question_ids


def record_submission(path, qid, answer, response, required):
    if not isinstance(response, dict):
        raise ValueError("invalid platform response")
    result = read_artifact(path) if path.exists() else {
        "schema_version": 3, "answers": {}, "solved": [], "platform_verification": {},
        "verification_source": "launcher_platform", "stop_reason": "interrupted"}
    correct = response.get("correct") is True or response.get("status") in {"correct", "already_solved"}
    # Retries cannot invalidate or replace an answer already accepted by the
    # platform. In particular, already_solved does not verify a different guess.
    if qid not in result["answers"]:
        result["platform_verification"][qid] = {"correct": correct, "status": response.get("status")}
        if correct:
            result["answers"][qid] = answer
    result["solved"] = sorted(result["answers"])
    # An accepted answer is partial evidence until the required questions are
    # known; missing metadata cannot establish completion of the challenge.
    result["fully_solved"] = bool(required) and set(required) <= set(result["solved"])
    atomic_json(path, result)
    return result
