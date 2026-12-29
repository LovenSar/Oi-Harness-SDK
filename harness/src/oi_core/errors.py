"""Typed failures shared by model adapters and the runtime engine."""
from __future__ import annotations

from enum import Enum


class ModelErrorKind(str, Enum):
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate_limit"
    QUOTA_EXHAUSTED = "quota_exhausted"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    SERVER = "server"
    CONTEXT_LIMIT = "context_limit"
    INVALID_REQUEST = "invalid_request"
    PROTOCOL = "protocol"
    INCOMPLETE_RESPONSE = "incomplete_response"
    BUDGET_EXCEEDED = "budget_exceeded"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    UNKNOWN = "unknown"


class ModelResponseErrorKind(str, Enum):
    """Provider-neutral classifications carried by a normalized response."""

    MODEL_REFUSAL = "MODEL_REFUSAL"
    PROVIDER_CONTENT_FILTER = "PROVIDER_CONTENT_FILTER"
    INCOMPLETE_REASONING = "INCOMPLETE_REASONING"
    TRANSPORT_ERROR = "TRANSPORT_ERROR"
    MISSING_AUTHORIZATION = "MISSING_AUTHORIZATION"
    AMBIGUOUS_REQUEST = "AMBIGUOUS_REQUEST"
    CAPABILITY_GAP = "CAPABILITY_GAP"
    FORMAT_ERROR = "FORMAT_ERROR"
    UNKNOWN_ERROR = "UNKNOWN_ERROR"


class ModelRequestError(RuntimeError):
    """A normalized model failure with retry metadata, safe to expose to policy."""

    def __init__(self, message: str, *, kind: ModelErrorKind | str = ModelErrorKind.UNKNOWN,
                 retryable: bool = False, status_code: int | None = None,
                 retry_after: float | None = None, request_attempts: int = 1,
                 input_tokens: int | None = None, output_tokens: int | None = None):
        """Build one normalized failure.

        An unrecognized ``kind`` degrades to ``UNKNOWN`` on purpose: provider
        payloads are untrusted input and must never abort error construction.
        A negative or non-int attempt/token count, by contrast, is a local
        programming error and raises ``ValueError``.
        """
        super().__init__(message)
        try:
            self.kind = ModelErrorKind(kind)
        except (TypeError, ValueError):
            self.kind = ModelErrorKind.UNKNOWN
        self.retryable = bool(retryable)
        self.status_code = status_code
        self.retry_after = retry_after
        if type(request_attempts) is not int or request_attempts < 0:
            raise ValueError("request_attempts must be a non-negative integer")
        self.request_attempts = request_attempts
        for name, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a non-negative integer")
            setattr(self, name, value)
