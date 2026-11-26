"""Short-lived job capabilities; permanent credentials never enter solver containers."""
import os
import secrets
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from http_support import request_json
from runtime_support import atomic_json, read_artifact, valid_id
from verify_result import required_questions


class BrokerError(Exception):
    def __init__(self, message, status=403):
        super().__init__(message)
        self.status = status


class AgentBroker:
    def __init__(self, ledger=None):
        self.lock = threading.RLock()
        self.grants = {}
        # Revoked capabilities cannot start work, but an accepted submission may
        # still be writing its trusted receipt. Keep it joinable until it drains.
        self.draining = {}
        self.ledger = Path(ledger) if ledger else None

    def reserve_daily_call(self):
        if self.ledger is None:
            return
        with self.lock:
            today = datetime.now(timezone.utc).date()
            try:
                limit = int(os.getenv('CORTEX_DAILY_MODEL_CALLS', '300'))
                if limit < 1:raise ValueError('nonpositive daily budget')
            except ValueError as exc:
                raise BrokerError('daily model call budget configuration is invalid', 503) from exc
            data = read_artifact(self.ledger) if self.ledger.exists() else {'day':today.isoformat(),'calls':0}
            count = data.get('calls')
            try:
                day = date.fromisoformat(data['day'])
                if day.isoformat()!=data['day'] or type(count) is not int or count < 0:
                    raise ValueError('invalid ledger fields')
            except (KeyError,TypeError,ValueError) as exc:
                raise BrokerError('model call ledger is corrupt', 503) from exc
            if day > today:
                raise BrokerError('UTC clock moved behind model ledger; review host time before retrying', 503)
            if day < today:
                data = {'day': today.isoformat(), 'calls': 0}
                count = 0
            if count >= limit:
                raise BrokerError('UTC daily solver call budget exhausted', 429)
            data['calls'] += 1
            atomic_json(self.ledger, data)

    def register(self, job, runs, call_limit):
        try:
            question_ids = required_questions(job.get("meta"))
        except ValueError as exc:
            raise BrokerError(str(exc), 502) from exc
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.grants[token] = dict(job=job["id"], deadline=time.monotonic() + job["timeout"] + 300,
                calls=0, submits=0, limit=call_limit, runs=runs,
                questions=question_ids,
                lock=threading.Lock())
        return token

    def revoke(self, token, wait=False):
        with self.lock:
            grant = self.grants.pop(token, None)
            if grant is not None:
                self.draining[token] = grant
            else:
                grant = self.draining.get(token)
        if grant is not None:
            acquired = (grant["lock"].acquire(timeout=35) if wait
                        else grant["lock"].acquire(blocking=False))
            if not acquired and wait:
                raise BrokerError("job has an unresolved broker request", 409)
            if acquired:
                grant["lock"].release()
                with self.lock:
                    if self.draining.get(token) is grant:
                        self.draining.pop(token)

    def revoke_job(self, job_id):
        """Reject new requests immediately; in-flight work remains joinable."""
        with self.lock:
            tokens = [token for token, grant in self.grants.items() if grant["job"] == job_id]
            for token in tokens:
                self.draining[token] = self.grants.pop(token)
            tokens = [token for token, grant in self.draining.items() if grant["job"] == job_id]
        for token in tokens:
            self.revoke(token)

    def _remaining(self, token, grant):
        """Authorize dispatch after potentially slow local preparation."""
        with self.lock:
            if self.grants.get(token) is not grant:
                raise BrokerError("revoked job capability")
            remaining = grant["deadline"] - time.monotonic()
            if remaining <= 0:
                raise BrokerError("expired job capability")
            return remaining

    def handle(self, token, action, payload, platform_call, model_key):
        with self.lock:
            grant = self.grants.get(token)
            if not grant or time.monotonic() >= grant["deadline"]:
                raise BrokerError("expired or invalid job capability")
        if action not in {"llm", "submit"} or not isinstance(payload, dict):
            raise BrokerError("invalid agent request", 400)
        if not grant["lock"].acquire(blocking=False):
            raise BrokerError("job already has an active request", 429)
        try:
            with self.lock:
                if self.grants.get(token) is not grant:
                    raise BrokerError("revoked job capability")
            if action == "llm":
                messages = payload.get("messages")
                if (set(payload) - {"messages", "max_tokens"} or not isinstance(messages, list)
                    or not 1 <= len(messages) <= 100
                    or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                           or not isinstance(m["role"], str) or m["role"] not in {"system", "user", "assistant"}
                           or not isinstance(m["content"], str) for m in messages)):
                    raise BrokerError("invalid messages", 400)
                maximum = int(os.getenv("LLM_MAX_TOKENS", "128000"))
                requested = payload.get("max_tokens", maximum)
                if type(requested) is not int or not 1 <= requested <= maximum:
                    raise BrokerError("invalid model output budget", 400)
                if grant["calls"] >= grant["limit"]:
                    raise BrokerError("job model budget exhausted", 429)
                self.reserve_daily_call()
                grant["calls"] += 1
                base = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
                if "://" not in base:
                    base = "https://" + base
                if urlsplit(base).path in {"", "/"}:
                    base += "/v1"
                body = {"model": os.getenv("LLM_MODEL", "deepseek-reasoner"), "messages": messages, "max_tokens": requested}
                if os.getenv("LLM_REASONING_EFFORT"):
                    body["reasoning_effort"] = os.environ["LLM_REASONING_EFFORT"]
                key = model_key()
                remaining = self._remaining(token, grant)
                response = request_json(base + "/chat/completions", key, "POST", body,
                    timeout=min(240, remaining))
                choices = response.get("choices")
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    raise BrokerError("model returned no choices", 502)
                message = choices[0].get("message")
                if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                    raise BrokerError("model returned no text content", 502)
                return {"content": message["content"]}
            if set(payload) != {"question_id", "answer"}:
                raise BrokerError("invalid submission fields", 400)
            qid, answer = payload["question_id"], payload["answer"]
            if not valid_id(qid) or not isinstance(answer, str) or not 1 <= len(answer) <= 2000:
                raise BrokerError("invalid submission", 400)
            if qid not in grant["questions"]:
                raise BrokerError("question is outside this job")
            if grant["submits"] >= grant["limit"] * 2:
                raise BrokerError("job submission budget exhausted", 429)
            instance = read_artifact(grant["runs"] / ".instances" / (grant["job"] + ".json"))
            iid = instance.get("instance_id")
            if not valid_id(iid):
                raise BrokerError("trusted instance record missing", 409)
            self._remaining(token, grant)
            grant["submits"] += 1
            response = platform_call("POST", "/api/v1/submissions", {"instance_id": iid, "question_id": qid, "answer": answer})
            if not isinstance(response,dict):raise BrokerError('invalid platform response',502)
            # No arbitrary upstream fields or credentials enter task capabilities.
            response={k:response[k] for k in ('correct','status','message','id') if k in response}
            from verify_result import record_submission
            record_submission(grant["runs"] / ".verified" / (grant["job"] + ".json"), qid, answer, response, grant["questions"])
            return response
        finally:
            with self.lock:
                if self.draining.get(token) is grant:
                    self.draining.pop(token)
            grant["lock"].release()
