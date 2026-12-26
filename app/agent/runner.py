"""通用工具调用 Agent 循环。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.agent.tools import ToolRuntime
from app.core.logging import get_logger
from app.llm.types import Usage

logger = get_logger(__name__)


@dataclass
class AgentRunResult:
    content: str = ""
    usage: Usage = field(default_factory=Usage)
    steps: int = 0
    finished: bool = False
    tool_call_count: int = 0


async def run_tool_agent(
    llm,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    runtime: ToolRuntime,
    max_steps: int = 6,
) -> AgentRunResult:
    usage = Usage()
    tool_calls_total = 0
    last_content = ""

    for step in range(1, max_steps + 1):
        response = await llm.agent_chat(messages, tools)
        usage.add(response.usage)
        last_content = response.content or last_content

        if not response.tool_calls:
            logger.info("agent finished at step %d (tool_calls=%d)", step, tool_calls_total)
            return AgentRunResult(
                content=response.content or "",
                usage=usage,
                steps=step,
                finished=True,
                tool_call_count=tool_calls_total,
            )

        messages.append(response.assistant_message())
        tool_calls_total += len(response.tool_calls)
        for call in response.tool_calls:
            logger.info("agent tool call step=%d name=%s args=%s",
                        step, call.name, json.dumps(call.arguments, ensure_ascii=False)[:200])
            result = await runtime.call(call.name, call.arguments)
            messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": result}
            )
            if call.name == "finalize_answer" and runtime.finalized:
                break
        if runtime.finalized:
            logger.info("agent finalized final SQL at step %d", step)
            return AgentRunResult(
                content=response.content or last_content,
                usage=usage,
                steps=step,
                finished=True,
                tool_call_count=tool_calls_total,
            )

    logger.warning("agent reached max steps (%d)", max_steps)
    return AgentRunResult(
        content=last_content,
        usage=usage,
        steps=max_steps,
        finished=False,
        tool_call_count=tool_calls_total,
    )
