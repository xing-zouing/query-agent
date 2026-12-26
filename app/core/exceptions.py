"""统一业务异常。"""
from __future__ import annotations

from typing import Any


class AppError(Exception):
    code = "internal_error"
    status_code = 500

    def __init__(self, message: str, *, details: Any = None, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.details = details
        if status_code is not None:
            self.status_code = status_code

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            payload["details"] = self.details
        return payload


class SQLValidationError(AppError):
    code = "sql_rejected"
    status_code = 400


class QueryExecutionError(AppError):
    code = "query_failed"
    status_code = 422


class QueryTimeoutError(AppError):
    code = "query_timeout"
    status_code = 504


class LLMError(AppError):
    code = "llm_error"
    status_code = 502


class TemplateError(AppError):
    code = "template_error"
    status_code = 400


class RateLimitError(AppError):
    code = "rate_limited"
    status_code = 429

    def __init__(self, message: str, retry_after: int = 1):
        super().__init__(message, details={"retry_after": retry_after})
        self.retry_after = retry_after


class ConflictError(AppError):
    code = "conflict"
    status_code = 409


class QueueFullError(AppError):
    code = "server_busy"
    status_code = 503


class NotFoundError(AppError):
    code = "not_found"
    status_code = 404
