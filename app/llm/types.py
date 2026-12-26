"""LLM 调用的通用数据结构。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def add(self, other: "Usage") -> "Usage":
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        return self

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = "{}"


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw_message: dict[str, Any] = field(default_factory=dict)
    model: str = ""

    def assistant_message(self) -> dict[str, Any]:
        """构造回传给 Chat Completions 的 assistant 消息。"""
        payload: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.raw_arguments or json.dumps(
                        tc.arguments, ensure_ascii=False
                    )},
                }
                for tc in self.tool_calls
            ]
        return payload


@dataclass
class SQLDraft:
    sql: str
    explanation: str = ""
    tables_used: list[str] = field(default_factory=list)
    confidence: float = 0.0
    usage: Usage = field(default_factory=Usage)


@dataclass
class RetrievedContext:
    text: str
    source: str
    title: str
    score: float
    chunk_id: str = ""
    chunk_index: int = 0
