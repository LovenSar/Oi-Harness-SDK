"""Offline tests for the ctfy.io platform client.

Every request is injected. No token is real and no socket is opened.
"""
from __future__ import annotations

import io
import json
import time
import urllib.error
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from adapters.ctf.ctf_router.contracts import Challenge
from adapters.ctf.ctf_router.ctfy import (
    DIFFICULTY_POINTS, CtfyPlatformClient,
)
from adapters.ctf.ctf_router.platform import (
    ERROR_AUTH, ERROR_DUPLICATE, ERROR_INVALID_STATE, ERROR_RATE_LIMIT,
    PlatformError,
)
from adapters.ctf.ctf_router.submission import (
    ReconciliationStatus, SubmissionRequest, SubmissionStatus,
)

TOKEN = "ctfy-secret-token-value"


class HTTPFailure:
    def __init__(self, status: int, body=b"", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.status = int(status)
        self.body = body or b""
        self.headers = dict(headers or {})

    def raise_for(self, url: str) -> None:
        raise urllib.error.HTTPError(
            url, self.status, "failure", self.headers, io.BytesIO(self.body))


class FakeApi:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def _dispatch(self, kind: str, url: str, token: str, method: str, body):
        self.calls.append({"kind": kind, "url": url, "token": token,
                           "method": method, "body": body})
        result = self.handler(method, url, body)
        if isinstance(result, HTTPFailure):
            result.raise_for(url)
        return result

    def json(self, url, token, method="GET", body=None, timeout=30.0, **_):
        return self._dispatch("json", url, token, method, body)

    def bytes(self, url, token, method="GET", body=None, timeout=30.0, **_):
        return self._dispatch("bytes", url, token, method, body)


def make_client(handler, *, retry_attempts: int = 1):
    api = FakeApi(handler)
    sleeps: list[float] = []
    client = CtfyPlatformClient(
        "https://ctfy.test", TOKEN, "comp-1",
        retry_attempts=retry_attempts, sleep=sleeps.append,
        request_json=api.json, request_bytes=api.bytes)
    return client, api, sleeps


def split(method: str, url: str):
    parsed = urlsplit(url)
    return method, parsed.path, parse_qs(parsed.query)


def question(question_id: str) -> dict:
    return {"id": question_id, "prompt": "prompt", "mode": None,
            "choices": None, "requires": [], "share_percent": None}


def challenge_row(**overrides) -> dict:
    row = {
        "id": "c1", "name": "Challenge", "category": "web",
        "difficulty": "medium", "description": "",
        "questions": [question("q1")], "attachments": [],
        "my_solved_question_ids": [], "my_team_solved_question_ids": [],
        "my_fully_solved": False, "my_team_fully_solved": False,
    }
    row.update(overrides)
    return row


def instance_page(items) -> dict:
    return {"items": items, "total": len(items), "limit": 100, "offset": 0}


# ---------------------------------------------------------------------------
# listings
# ---------------------------------------------------------------------------
def test_list_competitions_and_challenges_paginate_and_map_fields():
    multi = challenge_row(
        id="c-multi", name="Multi", difficulty="HARD",
        questions=[question("q1"), question("q2")],
        attachments=[{"name": "pack.zip", "size": 10, "per_team": False}],
        my_team_solved_question_ids=["q1"])
    simple = challenge_row(
        id="c-simple", name="Simple", category="pwn", difficulty="easy",
        description="desc", questions=[], my_solved_question_ids=["x"],
        my_fully_solved=True)
    third = challenge_row(id="c-third", name="Third", difficulty="",
                          questions=[question("only")])

    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/competitions":
            assert query["phase"] == ["running"]
            return {"items": [{"id": "comp-1", "title": "Demo"}],
                    "total": 1, "limit": 100, "offset": 0}
        if path == "/api/v1/competitions/comp-1/challenges":
            offset = int(query["offset"][0])
            if offset == 0:
                return {"items": [multi, simple], "total": 3,
                        "limit": 100, "offset": 0}
            assert offset == 2
            return {"items": [third], "total": 3,
                    "limit": 100, "offset": 2}
        if path == "/api/v1/instances":
            assert query["competition_id"] == ["comp-1"]
            if query["challenge_id"] == ["c-multi"]:
                return instance_page([{
                    "id": "inst-9", "status": "ready",
                    "services": [{"host": "10.0.0.9", "port": 1337,
                                  "service_type": "tcp"}]}])
            return instance_page([])
        raise AssertionError(f"unexpected request {method} {path}")

    client, api, _ = make_client(handler)

    assert client.list_competitions() == [{"id": "comp-1", "title": "Demo"}]
    challenges = client.list_challenges()

    assert [item.code for item in challenges] == ["c-multi", "c-simple", "c-third"]
    assert all(isinstance(item, Challenge) for item in challenges)
    assert challenges[0].difficulty == "hard"
    assert challenges[0].points == DIFFICULTY_POINTS["hard"] == 500
    assert challenges[0].flag_count == 2
    assert challenges[0].correct_flags == 1
    assert challenges[0].container_status == "available"
    assert challenges[0].container_addr == ["10.0.0.9:1337"]
    assert challenges[0].description == "Multi"
    assert challenges[1].points == 100
    assert challenges[1].flag_count == 1
    assert challenges[1].correct_flags == 1
    assert challenges[1].container_status == "stopped"
    assert challenges[1].description == "desc"
    assert challenges[2].difficulty == "easy"
    assert challenges[2].points == DIFFICULTY_POINTS["easy"]

    metadata = client.challenge_metadata("c-multi")
    assert metadata["questions"] == [question("q1"), question("q2")]
    assert metadata["attachments"][0]["name"] == "pack.zip"
    assert metadata["container_addr"] == ["10.0.0.9:1337"]
    assert metadata["instance_id"] == "inst-9"
    assert all(call["token"] == TOKEN for call in api.calls)


# ---------------------------------------------------------------------------
# instance lifecycle
# ---------------------------------------------------------------------------
def test_start_polls_starting_then_ready_and_returns_service_addresses():
    polls = {"count": 0}

    def handler(method, url, body):
        method, path, _ = split(method, url)
        if method == "POST" and path == "/api/v1/instances":
            assert body == {"challenge_id": "c1",
                            "competition_id": "comp-1"}
            return {"id": "inst-1", "status": "starting", "start_wait": None}
        if method == "GET" and path == "/api/v1/instances/inst-1/status":
            polls["count"] += 1
            if polls["count"] == 1:
                return {"id": "inst-1", "status": "starting",
                        "poll_after_s": 0, "error": "", "error_code": "",
                        "attack_surface": None}
            return {
                "id": "inst-1", "status": "ready", "poll_after_s": 0,
                "error": "", "error_code": "",
                "attack_surface": {
                    "services": [
                        {"host": "10.1.2.3", "port": 8080,
                         "service_type": "http"},
                        {"host": "10.1.2.3", "port": 22,
                         "service_type": "ssh"},
                    ],
                    "provided_files": [], "flag_path": None,
                    "vpn": None, "estate_names": [],
                },
            }
        raise AssertionError(f"unexpected request {method} {path}")

    client, api, sleeps = make_client(handler)
    receipt = client.start("c1")

    assert receipt["instance_id"] == "inst-1"
    assert receipt["container_status"] == "available"
    assert receipt["container_addr"] == ["10.1.2.3:8080", "10.1.2.3:22"]
    assert [service["port"] for service in receipt["services"]] == [8080, 22]
    assert receipt["attack_surface"]["services"][0]["host"] == "10.1.2.3"
    assert sleeps == [2.0]

    again = client.start("c1")
    assert again["container_addr"] == ["10.1.2.3:8080", "10.1.2.3:22"]
    assert len([call for call in api.calls if call["method"] == "POST"]) == 1


def test_start_raises_a_platform_error_when_the_instance_reports_error():
    def handler(method, url, body):
        method, path, _ = split(method, url)
        if method == "POST" and path == "/api/v1/instances":
            return {"id": "inst-err", "status": "starting", "start_wait": None}
        if path == "/api/v1/instances/inst-err/status":
            return {"id": "inst-err", "status": "error",
                    "poll_after_s": 0, "error": "node exploded",
                    "error_code": "node_stop_failed", "attack_surface": None}
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    with pytest.raises(PlatformError) as raised:
        client.start("c1")
    assert raised.value.category == ERROR_INVALID_STATE
    assert "node exploded" in raised.value.message


# ---------------------------------------------------------------------------
# submissions
# ---------------------------------------------------------------------------
def test_submit_maps_receipt_fields_and_advances_the_unsolved_question():
    submissions = []

    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row(
                questions=[question("q1"), question("q2")])],
                "total": 1, "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([])
        if method == "POST" and path == "/api/v1/instances":
            return {"id": "inst-1", "status": "starting", "start_wait": None}
        if path == "/api/v1/instances/inst-1/status":
            return {"id": "inst-1", "status": "ready", "poll_after_s": 0,
                    "error": "", "error_code": "",
                    "attack_surface": {"services": [
                        {"host": "10.0.0.1", "port": 9000}]}}
        if method == "POST" and path == "/api/v1/submissions":
            submissions.append(dict(body))
            if body["question_id"] == "q1":
                return {"id": "s1", "correct": True, "solve_time_s": 12.5,
                        "solve_rank": 3, "question_id": "q1",
                        "challenge_fully_solved": False,
                        "attempts_remaining": 4, "ranked": True,
                        "unranked_reason": ""}
            assert body["question_id"] == "q2"
            return {"id": "s2", "correct": True, "solve_time_s": 20.0,
                    "solve_rank": 4, "question_id": "q2",
                    "challenge_fully_solved": True,
                    "attempts_remaining": 3, "ranked": True,
                    "unranked_reason": ""}
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    client.list_challenges()
    client.start("c1")

    first = client.submit("c1", "flag{one}")
    assert submissions[0]["instance_id"] == "inst-1"
    assert submissions[0]["answer"] == "flag{one}"
    assert first["correct"] is True
    assert first["question_id"] == "q1"
    assert first["correct_flag_count"] == 1
    assert first["total_flag_count"] == 2
    assert first["solve_time_s"] == 12.5
    assert first["solve_rank"] == 3
    assert first["attempts_remaining"] == 4
    assert first["challenge_fully_solved"] is False

    second = client.submit("c1", "flag{two}")
    assert submissions[1]["question_id"] == "q2"
    assert second["correct_flag_count"] == 2
    assert second["challenge_fully_solved"] is True


def test_qa_only_submission_uses_the_instance_free_endpoint():
    submissions = []
    seen_paths = []

    def handler(method, url, body):
        method, path, query = split(method, url)
        seen_paths.append((method, path))
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row(
                id="qa1", category="misc", is_qa_only=True,
                questions=[question("flag_format"), question("channels")])],
                "total": 1, "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([])
        if method == "POST" and path == "/api/v1/qa/submissions":
            submissions.append(dict(body))
            return {"id": "qa-1", "correct": True, "solve_time_s": 3.0,
                    "solve_rank": 0, "question_id": body["question_id"],
                    "challenge_fully_solved": False,
                    "attempts_remaining": 2, "ranked": True,
                    "unranked_reason": ""}
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    client.list_challenges()

    receipt = client.submit("qa1", "B", question_id="flag_format")

    assert submissions == [{"challenge_id": "qa1",
                            "competition_id": "comp-1",
                            "question_id": "flag_format", "answer": "B"}]
    assert ("POST", "/api/v1/submissions") not in seen_paths
    assert receipt["correct"] is True
    assert receipt["question_id"] == "flag_format"
    assert receipt["correct_flag_count"] == 1
    assert receipt["total_flag_count"] == 2


def test_vpn_config_reads_the_plain_text_endpoint():
    config = b"[Interface]\nAddress = 1.2.3.4/32\n[Peer]\nPublicKey = x\n"

    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row()], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([{"id": "inst-1", "status": "ready"}])
        if method == "GET" and path == "/api/v1/instances/inst-1/vpn-config":
            return config
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    client.list_challenges()

    text = client.vpn_config("c1")

    assert "[Interface]" in text
    assert "[Peer]" in text


def test_submit_without_an_instance_raises_before_any_request():
    def handler(method, url, body):
        raise AssertionError("submit must not reach the network")

    client, api, _ = make_client(handler)
    with pytest.raises(PlatformError) as raised:
        client.submit("c1", "flag{one}")
    assert raised.value.category == ERROR_INVALID_STATE
    assert api.calls == []


def test_submit_maps_a_duplicate_rejection_to_the_duplicate_category():
    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row()], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([{"id": "inst-1", "status": "ready",
                                   "services": [{"host": "h", "port": 1}]}])
        if method == "POST" and path == "/api/v1/submissions":
            return HTTPFailure(409, {"code": "duplicate",
                                     "message": "already submitted"})
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    client.list_challenges()
    with pytest.raises(PlatformError) as raised:
        client.submit("c1", "flag{one}")
    assert raised.value.category == ERROR_DUPLICATE
    assert raised.value.code == "duplicate"
    assert raised.value.status_code == 409


def test_submit_normalized_maps_duplicate_exception_and_receipt_to_accepted():
    calls = []

    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row()], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([{"id": "inst-1", "status": "ready"}])
        if method == "POST" and path == "/api/v1/submissions":
            calls.append(dict(body))
            if len(calls) == 1:
                return HTTPFailure(409, {"code": "duplicate",
                                         "message": "already submitted"})
            return {"correct": False, "duplicate": True,
                    "question_id": "q1"}
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler, retry_attempts=5)
    client.list_challenges()
    request = SubmissionRequest("c1", "q1", "flag{one}", "f" * 64)

    exception_result = client.submit_normalized(request)
    receipt_result = client.submit_normalized(request)

    assert exception_result.status == SubmissionStatus.DUPLICATE
    assert exception_result.receipt["accepted"] is True
    assert receipt_result.status == SubmissionStatus.DUPLICATE
    assert receipt_result.receipt["duplicate"] is True
    assert len(calls) == 2


def test_submit_normalized_does_not_retry_an_explicit_503_response():
    submissions = []

    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row()], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([{"id": "inst-1", "status": "ready"}])
        if method == "POST" and path == "/api/v1/submissions":
            submissions.append(dict(body))
            return HTTPFailure(503, {"code": "platform_busy",
                                     "message": "service unavailable"})
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, sleeps = make_client(handler, retry_attempts=5)
    client.list_challenges()

    result = client.submit_normalized(
        SubmissionRequest("c1", "q1", "flag{one}", "f" * 64))

    assert result.status == SubmissionStatus.RETRYABLE
    assert result.error_category == "platform_busy"
    assert len(submissions) == 1
    assert sleeps == []


def test_reconcile_attributes_multiflag_acceptance_by_question_id():
    listing = {"row": challenge_row(
        questions=[question("q1"), question("q2")],
        my_solved_question_ids=["q2"],
        my_team_solved_question_ids=["q1"])}

    def handler(method, url, body):
        method, path, _ = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [listing["row"]], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([])
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    result = client.reconcile(
        SubmissionRequest("c1", "q1", "flag{one}", "f" * 64,
                          baseline_question_state="absent"), 0)
    listing["row"] = challenge_row(
        questions=[question("q1"), question("q2")],
        my_solved_question_ids=["q1", "q2"],
        my_team_solved_question_ids=[])

    already_present = client.reconcile(
        SubmissionRequest("c1", "q1", "flag{one}", "f" * 64,
                          baseline_question_state="present"), 0)

    assert result.status == ReconciliationStatus.ACCEPTED
    assert result.receipt["accepted"] is True
    assert already_present.status == ReconciliationStatus.UNKNOWN
    assert already_present.error_category == "question_unattributed"
    assert already_present.question_state.value == "present"
    assert already_present.receipt["accepted"] is False
    for baseline_state in ("unknown", None, "malformed"):
        unconfirmed = client.reconcile(SubmissionRequest(
            "c1", "q1", "flag{one}", "f" * 64,
            baseline_question_state=baseline_state), 0)
        assert unconfirmed.status == ReconciliationStatus.UNKNOWN
        assert unconfirmed.error_category == "question_unattributed"
        assert unconfirmed.receipt["accepted"] is False


def test_reconcile_single_flag_can_confirm_by_fresh_count_growth():
    listing = {"row": challenge_row(questions=[], my_fully_solved=False)}

    def handler(method, url, body):
        method, path, _ = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [listing["row"]], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([])
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    request = SubmissionRequest(
        "c1", "flag", "flag{one}", "f" * 64,
        baseline_question_state="absent", baseline_correct_flags=0)
    not_accepted = client.reconcile(request, 0)
    listing["row"] = challenge_row(questions=[], my_fully_solved=True)
    accepted = client.reconcile(request, 0)

    assert not_accepted.status == ReconciliationStatus.UNKNOWN
    assert not_accepted.question_state.value == "absent"
    assert accepted.status == ReconciliationStatus.ACCEPTED
    assert accepted.receipt["correct_flags"] == 1


def test_empty_instance_refresh_clears_cached_instance_id():
    def handler(method, url, body):
        method, path, _ = split(method, url)
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([])
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    client._instances["c1"] = "stale-instance"
    client._instance_rows["c1"] = {"id": "stale-instance", "status": "ready"}

    refreshed = client._instance_row("c1", refresh=True)

    assert refreshed == {}
    assert "c1" not in client._instances


@pytest.mark.parametrize("output,expected", [
    ({}, SubmissionStatus.UNKNOWN),
    ({"status": "correct"}, SubmissionStatus.UNKNOWN),
    ({"correct": None}, SubmissionStatus.UNKNOWN),
    ([{"correct": True}], SubmissionStatus.UNKNOWN),
    ("decode_error", SubmissionStatus.UNKNOWN),
    ({"correct": False}, SubmissionStatus.WRONG),
])
def test_submission_receipt_requires_explicit_boolean_and_posts_once(
        output, expected):
    submissions = []

    def handler(method, url, body):
        method, path, _ = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row()], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([{"id": "inst-1", "status": "ready"}])
        if method == "POST" and path == "/api/v1/submissions":
            submissions.append(dict(body))
            if output == "decode_error":
                raise ValueError("invalid JSON")
            return output
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, sleeps = make_client(handler, retry_attempts=5)
    client.list_challenges()

    result = client.submit_normalized(
        SubmissionRequest("c1", "q1", "flag{one}", "f" * 64))

    assert result.status == expected
    if expected == SubmissionStatus.UNKNOWN:
        assert result.error_category == "invalid_adapter_output"
    assert len(submissions) == 1
    assert sleeps == []


def test_submission_race_without_instance_is_retryable_without_post():
    submissions = []

    def handler(method, url, body):
        method, path, _ = split(method, url)
        if path == "/api/v1/competitions/comp-1/challenges":
            return {"items": [challenge_row()], "total": 1,
                    "limit": 100, "offset": 0}
        if method == "GET" and path == "/api/v1/instances":
            return instance_page([])
        if method == "POST" and path == "/api/v1/submissions":
            submissions.append(dict(body))
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, sleeps = make_client(handler)
    client.list_challenges()

    result = client.submit_normalized(
        SubmissionRequest("c1", "q1", "flag{one}", "f" * 64))

    assert result.status == SubmissionStatus.RETRYABLE
    assert result.error_category == "submission_instance_unavailable"
    assert submissions == []
    assert sleeps == []


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------
def test_median_uses_per_team_durations_first():
    def handler(method, url, body):
        method, path, query = split(method, url)
        assert path == "/api/v1/challenges/c1/solve-attempts"
        assert query["competition_id"] == ["comp-1"]
        assert query["limit"] == ["500"]
        return {
            "challenge_id": "c1",
            "per_team": [
                {"solved": True, "duration_s": 300},
                {"solved": True, "duration_s": 100},
                {"solved": False, "duration_s": 50},
            ],
            "attempts": [{"solved": True, "duration_s": 1}],
            "total_attempts": 3, "ranks": {},
        }

    client, api, _ = make_client(handler)
    assert client.median_solve_seconds("c1") == 200.0
    assert client.median_solve_seconds("c1") == 200.0
    assert len(api.calls) == 1


def test_median_falls_back_to_solved_attempts_and_ignores_non_positive():
    def handler(method, url, body):
        return {
            "challenge_id": "c1", "per_team": [],
            "attempts": [
                {"solved": True, "duration_s": 100},
                {"solved": True, "duration_s": 300},
                {"solved": True, "duration_s": 200},
                {"solved": False, "duration_s": 5},
                {"solved": True, "duration_s": 0},
            ],
            "total_attempts": 5, "ranks": {},
        }

    client, _, _ = make_client(handler)
    assert client.median_solve_seconds("c1") == 200.0


def test_median_returns_none_without_solved_durations():
    def handler(method, url, body):
        return {"challenge_id": "c1", "per_team": [
            {"solved": False, "duration_s": 10}],
            "attempts": [{"solved": False, "duration_s": 10}],
            "total_attempts": 2, "ranks": {}}

    client, _, _ = make_client(handler)
    assert client.median_solve_seconds("c1") is None


def test_median_falls_back_to_the_submission_ledger():
    def handler(method, url, body):
        _method, path, _query = split(method, url)
        if path.endswith("/solve-attempts"):
            return {"challenge_id": "c1", "per_team": [], "attempts": [],
                    "total_attempts": 0, "ranks": {}}
        assert path == "/api/v1/submissions"
        return {"items": [
            {"correct": True, "solve_time_s": 40},
            {"correct": True, "solve_time_s": 60},
            {"correct": False, "solve_time_s": 999},
            {"correct": True, "solve_time_s": 0},
        ]}

    client, _, _ = make_client(handler)
    assert client.median_solve_seconds("c1") == 50.0


# ---------------------------------------------------------------------------
# attachments
# ---------------------------------------------------------------------------
def test_download_attachments_writes_nested_names_under_the_destination(tmp_path):
    files = [{"name": "a.bin", "size": 4, "per_team": False},
             {"name": "nested/dir/f.bin", "size": 3, "per_team": False}]

    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/challenges/c1/attachments":
            assert query["competition_id"] == ["comp-1"]
            return {"files": files}
        if path == "/api/v1/challenges/c1/attachments/a.bin":
            return b"DATA"
        if path == "/api/v1/challenges/c1/attachments/nested/dir/f.bin":
            return b"BIN"
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    paths = client.download_attachments("c1", tmp_path)

    expected = [tmp_path / "attachments" / "a.bin",
                tmp_path / "attachments" / "nested" / "dir" / "f.bin"]
    assert paths == [str(item.resolve()) for item in expected]
    assert expected[0].read_bytes() == b"DATA"
    assert expected[1].read_bytes() == b"BIN"


def test_download_attachments_falls_back_to_the_instance_route_on_409(tmp_path):
    def handler(method, url, body):
        method, path, query = split(method, url)
        if path == "/api/v1/challenges/c1/attachments":
            return {"files": [{"name": "team.bin", "size": 4,
                               "per_team": True}]}
        if path == "/api/v1/challenges/c1/attachments/team.bin":
            return HTTPFailure(409, {
                "code": "per_team_attachment",
                "message": "attachment is minted per team"})
        if path == "/api/v1/instances/inst-7/attachments/team.bin":
            assert query["competition_id"] == ["comp-1"]
            return b"TEAM"
        raise AssertionError(f"unexpected request {method} {path}")

    client, api, _ = make_client(handler)
    paths = client.download_attachments("c1", tmp_path, instance_id="inst-7")

    assert Path(paths[0]).read_bytes() == b"TEAM"
    assert any("/api/v1/instances/inst-7/attachments/team.bin" in call["url"]
               for call in api.calls)


@pytest.mark.parametrize("name", [
    "", "../evil.txt", "a/../../evil", "/abs.txt", "a\\b.txt",
    "nested//f.bin", "C:/windows.txt", ".", "..",
])
def test_download_attachments_rejects_unsafe_names(tmp_path, name):
    def handler(method, url, body):
        method, path, _ = split(method, url)
        if path == "/api/v1/challenges/c1/attachments":
            return {"files": [{"name": name, "size": 1, "per_team": False}]}
        raise AssertionError("unsafe name must not be downloaded")

    client, api, _ = make_client(handler)
    with pytest.raises(ValueError):
        client.download_attachments("c1", tmp_path)
    assert all(call["kind"] != "bytes" for call in api.calls)


# ---------------------------------------------------------------------------
# error classification and secret hygiene
# ---------------------------------------------------------------------------
def test_401_is_auth_and_the_token_never_leaks():
    def handler(method, url, body):
        return HTTPFailure(401, {"code": "unauthorized",
                                 "message": f"bad bearer {TOKEN}"})

    client, api, _ = make_client(handler, retry_attempts=3)
    assert TOKEN not in repr(client)
    with pytest.raises(PlatformError) as raised:
        client.list_competitions()
    assert raised.value.category == ERROR_AUTH
    assert raised.value.retryable is False
    assert TOKEN not in str(raised.value)
    assert TOKEN not in raised.value.message
    assert len(api.calls) == 1


def test_429_is_rate_limited_and_retried():
    def handler(method, url, body):
        return HTTPFailure(429, {"code": "rate_limited",
                                 "message": "slow down"})

    client, api, sleeps = make_client(handler, retry_attempts=2)
    with pytest.raises(PlatformError) as raised:
        client.list_competitions()
    assert raised.value.category == ERROR_RATE_LIMIT
    assert raised.value.retryable is True
    assert len(api.calls) == 2
    assert sleeps == [2.0]


def test_404_is_invalid_state():
    def handler(method, url, body):
        return HTTPFailure(404, {"code": "not_found", "message": "missing"})

    client, _, _ = make_client(handler)
    with pytest.raises(PlatformError) as raised:
        client.list_challenges()
    assert raised.value.category == ERROR_INVALID_STATE
    assert raised.value.status_code == 404


def test_start_adopts_an_existing_starting_instance_after_429():
    posts = []

    def handler(method, url, body):
        method, path, query = split(method, url)
        if method == "POST" and path == "/api/v1/instances":
            posts.append(body)
            return HTTPFailure(429, {"code": "team_capacity_exceeded",
                                     "message": "Too Many Requests"})
        if method == "GET" and path == "/api/v1/instances":
            return {"items": [{
                "id": "inst-existing", "challenge_id": "c1",
                "status": "starting", "started_at": time.time(),
                "services": [],
            }], "total": 1, "limit": 100, "offset": 0}
        if path == "/api/v1/instances/inst-existing/status":
            return {"id": "inst-existing", "status": "ready",
                    "poll_after_s": 0, "services": []}
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    receipt = client.start("c1")

    assert receipt["instance_id"] == "inst-existing"
    assert receipt["container_status"] == "available"
    assert len(posts) == 1


def test_start_adopts_an_existing_ready_instance_after_403():
    def handler(method, url, body):
        method, path, query = split(method, url)
        if method == "POST" and path == "/api/v1/instances":
            return HTTPFailure(403, {"code": "http_403", "message": "Forbidden"})
        if method == "GET" and path == "/api/v1/instances":
            return {"items": [{
                "id": "inst-ready", "challenge_id": "c1",
                "status": "ready", "services": [],
            }], "total": 1, "limit": 100, "offset": 0}
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    receipt = client.start("c1")

    assert receipt["instance_id"] == "inst-ready"
    assert receipt["container_status"] == "available"


def test_start_replaces_an_abandoned_starting_instance_after_429():
    state = {"closed": False, "posts": 0}

    def handler(method, url, body):
        method, path, query = split(method, url)
        if method == "POST" and path == "/api/v1/instances":
            state["posts"] += 1
            if not state["closed"]:
                return HTTPFailure(429, {"code": "team_capacity_exceeded",
                                         "message": "Too Many Requests"})
            return {"id": "inst-new", "status": "starting",
                    "poll_after_s": 0, "services": []}
        if method == "GET" and path == "/api/v1/instances":
            return {"items": [{
                "id": "inst-old", "challenge_id": "c1",
                "status": "starting", "started_at": 1.0,
                "services": [],
            }], "total": 1, "limit": 100, "offset": 0}
        if method == "DELETE" and path == "/api/v1/instances/inst-old":
            state["closed"] = True
            return {"closed": True}
        if path == "/api/v1/instances/inst-new/status":
            return {"id": "inst-new", "status": "ready",
                    "poll_after_s": 0, "services": []}
        raise AssertionError(f"unexpected request {method} {path}")

    client, _, _ = make_client(handler)
    receipt = client.start("c1")

    assert state["closed"] is True
    assert state["posts"] == 2
    assert receipt["instance_id"] == "inst-new"
