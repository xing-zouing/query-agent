"""API 请求/响应模型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000, description="用户问题")
    session_id: str | None = Field(default=None, max_length=64)
    user_id: str | None = Field(default=None, max_length=64)
    use_cache: bool = True
    debug: bool = False


class ChatResponse(BaseModel):
    request_id: str
    session_id: str
    intent: dict[str, Any]
    answer: str
    sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    citations: list[dict[str, Any]] = Field(default_factory=list)
    cache: dict[str, Any] = Field(default_factory=dict)
    template: dict[str, Any] | None = None
    write_proposal: dict[str, Any] | None = None
    analysis: dict[str, Any] | None = None
    trace: list[dict[str, Any]] = Field(default_factory=list)
    usage: dict[str, int] = Field(default_factory=dict)
    elapsed_ms: int = 0
    error: str | None = None
    llm_mode: str = "mock"
    data_version: str | None = None


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=1, max_length=128)


class LoginResponse(BaseModel):
    token: str
    token_type: str = "bearer"
    expires_at: float
    user: dict[str, Any]


class CreateUserRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)
    role: str = Field(default="viewer", pattern="^(viewer|editor|admin)$")


class WriteConfirmRequest(BaseModel):
    proposal_id: str = Field(..., min_length=3, max_length=40)


class WriteRejectRequest(BaseModel):
    proposal_id: str = Field(..., min_length=3, max_length=40)


class CacheInvalidateRequest(BaseModel):
    category: str | None = Field(default=None, max_length=32,
                                description="为空表示全部失效并递增数据版本")
    reason: str = Field(default="manual", max_length=200)


class KBIngestRequest(BaseModel):
    paths: list[str] | None = Field(default=None, description="为空则摄入默认 data/knowledge")


class SQLAnalyzeRequest(BaseModel):
    sql: str = Field(..., min_length=1, max_length=20000)
    include_llm: bool = False
