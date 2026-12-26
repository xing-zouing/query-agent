"""DeepSeek Chat Completions 客户端（OpenAI 兼容协议）。"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from app.core.config import Settings, get_settings
from app.core.exceptions import LLMError
from app.core.logging import get_logger
from app.llm.parsing import extract_json
from app.llm.types import LLMResponse, ToolCall, Usage

logger = get_logger(__name__)


class DeepSeekClient:
    def __init__(self, settings: Settings | None = None):
        settings = settings or get_settings()
        from openai import AsyncOpenAI

        if not settings.deepseek_api_key:
            raise LLMError("未配置 DEEPSEEK_API_KEY")
        self.settings = settings
        self.model = settings.deepseek_model
        self.client = AsyncOpenAI(
            api_key=settings.deepseek_api_key,
            base_url=settings.deepseek_base_url,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,
        )

    async def close(self) -> None:
        await self.client.close()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.settings.llm_temperature if temperature is None else temperature,
            "max_tokens": max_tokens or self.settings.llm_max_tokens,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"
        if response_format:
            kwargs["response_format"] = response_format

        last_error: Exception | None = None
        for attempt in range(self.settings.llm_max_retries + 1):
            try:
                resp = await self.client.chat.completions.create(**kwargs)
                return self._convert(resp)
            except Exception as exc:  # openai 异常类型随版本变化，统一处理
                last_error = exc
                name = type(exc).__name__
                status = getattr(exc, "status_code", None)
                retryable = name in {
                    "APITimeoutError", "APIConnectionError", "RateLimitError",
                    "InternalServerError", "APIStatusError",
                } or (status is not None and int(status) >= 500)
                if attempt < self.settings.llm_max_retries and retryable:
                    delay = 1.5 * (attempt + 1)
                    logger.warning("DeepSeek 调用失败(%s)，%.1fs 后重试: %s", name, delay, exc)
                    await asyncio.sleep(delay)
                    continue
                break

        message = str(last_error)
        if "401" in message or "Unauthorized" in message:
            message = "DeepSeek API Key 无效，请检查 .env 中的 DEEPSEEK_API_KEY"
        elif "402" in message or "Insufficient Balance" in message:
            message = "DeepSeek 账户余额不足"
        elif "429" in message:
            message = "DeepSeek 调用频率受限，请稍后重试"
        raise LLMError(f"大模型调用失败: {message[:400]}")

    def _convert(self, resp: Any) -> LLMResponse:
        choice = resp.choices[0]
        message = choice.message
        raw = message.model_dump() if hasattr(message, "model_dump") else {}
        tool_calls: list[ToolCall] = []
        for tc in (getattr(message, "tool_calls", None) or []):
            raw_args = tc.function.arguments or "{}"
            try:
                parsed = json.loads(raw_args)
                if not isinstance(parsed, dict):
                    parsed = {"input": parsed}
            except Exception:
                parsed = {}
            tool_calls.append(
                ToolCall(id=tc.id, name=tc.function.name, arguments=parsed,
                         raw_arguments=raw_args)
            )
        usage = Usage()
        if getattr(resp, "usage", None):
            usage = Usage(
                prompt_tokens=int(resp.usage.prompt_tokens or 0),
                completion_tokens=int(resp.usage.completion_tokens or 0),
                total_tokens=int(resp.usage.total_tokens or 0),
            )
        return LLMResponse(
            content=(message.content or "").strip(),
            tool_calls=tool_calls,
            usage=usage,
            raw_message=raw,
            model=getattr(resp, "model", self.model),
        )

    async def chat_json(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> tuple[dict[str, Any] | None, LLMResponse]:
        resp = await self.chat(
            messages, response_format={"type": "json_object"}, **kwargs
        )
        return extract_json(resp.content), resp
