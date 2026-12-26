"""LLM 业务封装：意图、Text-to-SQL、总结、RAG 回答、SQL 分析、Agent 工具调用。"""
from __future__ import annotations

from typing import Any

from app.core.config import Settings, get_settings
from app.core.exceptions import LLMError
from app.core.logging import get_logger
from app.llm.client import DeepSeekClient
from app.llm.mock_engine import MockEngine
from app.llm.parsing import estimate_tokens, extract_sql
from app.llm.prompts import (
    CHITCHAT_SYSTEM,
    INTENT_SYSTEM,
    INTENT_USER,
    RAG_SYSTEM,
    RAG_USER,
    SQL_ANALYSIS_SYSTEM,
    SQL_ANALYSIS_USER,
    SQL_REPAIR_USER,
    SQL_SUMMARY_SYSTEM,
    SQL_SUMMARY_USER,
    SQL_SYSTEM,
    SQL_USER,
    TEMPLATE_SELECT_SYSTEM,
    TEMPLATE_SELECT_USER,
)
from app.llm.types import LLMResponse, RetrievedContext, SQLDraft, Usage

logger = get_logger(__name__)


def format_history(history: list[dict[str, str]] | None, max_chars: int = 1600) -> str:
    if not history:
        return ""
    lines = []
    for item in history[-8:]:
        role = "用户" if item.get("role") == "user" else "助手"
        content = (item.get("content") or "").replace("\n", " ")[:300]
        lines.append(f"{role}: {content}")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[-max_chars:]
    return f"\n【最近对话】\n{text}\n"


def _format_number(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _result_facts(columns: list[str], rows: list[list], max_facts: int = 5) -> str:
    """为总结模型提供程序化校验事实，避免把最大/最小/排序说错。"""
    if len(rows) < 2 or not columns:
        return ""
    first = rows[0]
    if not first or isinstance(first[0], (int, float)):
        return ""
    label_index = 0
    facts: list[str] = []
    for idx, column in enumerate(columns):
        if idx == label_index:
            continue
        numeric = [
            (row[label_index], row[idx])
            for row in rows
            if idx < len(row)
            and isinstance(row[idx], (int, float))
            and not isinstance(row[idx], bool)
        ]
        if len(numeric) < 2:
            continue
        values = [value for _, value in numeric]
        maximum, minimum = max(values), min(values)
        max_labels = list(dict.fromkeys(
            str(label) for label, value in numeric if value == maximum
        ))[:3]
        min_labels = list(dict.fromkeys(
            str(label) for label, value in numeric if value == minimum
        ))[:3]
        facts.append(
            f"- {column}: 最大 {_format_number(maximum)}（{'、'.join(max_labels)}）；"
            f"最小 {_format_number(minimum)}（{'、'.join(min_labels)}）"
        )
        if len(facts) >= max_facts:
            break
    return "\n".join(facts)


def _preview_table(columns: list[str], rows: list[list], limit: int = 20) -> str:
    def cell(value: Any) -> str:
        text = str(value)
        return text[:80]

    lines = ["\t".join(columns)]
    for row in rows[:limit]:
        lines.append("\t".join(cell(v) for v in row))
    return "\n".join(lines)


class LLMService:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.mode = self.settings.runtime_llm_mode
        self.mock = self.mode == "mock"
        self.cloud = self.mode == "deepseek"
        self._mock = MockEngine()
        self.client: DeepSeekClient | None = None
        if self.cloud:
            self.client = DeepSeekClient(self.settings)
        logger.info("LLM service ready (mode=%s, model=%s)",
                    self.mode, self.settings.deepseek_model if self.cloud else "none")

    async def close(self) -> None:
        if self.client:
            await self.client.close()

    # ------------------------------------------------------------- intent
    async def classify_intent(
        self,
        question: str,
        history: list[dict[str, str]] | None = None,
    ) -> tuple[dict | None, Usage]:
        if self.mode == "offline":
            return None, Usage()
        if self.mock:
            prompt = estimate_tokens(question) + 150
            completion = 60
            return (
                self._mock.classify_intent(question),
                Usage(prompt, completion, prompt + completion),
            )
        history_text = format_history(history) or "\n【最近对话】\n（无）\n"
        messages = [
            {"role": "system", "content": INTENT_SYSTEM},
            {
                "role": "user",
                "content": INTENT_USER.format(
                    question=question, history=history_text
                ),
            },
        ]
        try:
            data, resp = await self.client.chat_json(messages, temperature=0.0,
                                                     max_tokens=256)
            return data, resp.usage
        except LLMError as exc:
            logger.warning("意图分类 LLM 调用失败，回退规则: %s", exc)
            return None, Usage()

    # ------------------------------------------------------------- template
    async def select_template(
        self, question: str, catalog: str, dialect: str
    ) -> tuple[dict | None, Usage]:
        if not self.cloud:
            return None, Usage()
        from datetime import date

        messages = [
            {"role": "system", "content": TEMPLATE_SELECT_SYSTEM},
            {
                "role": "user",
                "content": TEMPLATE_SELECT_USER.format(
                    catalog=catalog,
                    question=question[:2000],
                    today=date.today().isoformat(),
                    dialect=dialect,
                ),
            },
        ]
        data, resp = await self.client.chat_json(
            messages, temperature=0.0, max_tokens=600
        )
        return data, resp.usage

    # ------------------------------------------------------------- SQL
    async def generate_sql(
        self,
        question: str,
        schema: str,
        category: str,
        dialect: str,
        history: list[dict[str, str]] | None = None,
        error_feedback: str | None = None,
        previous_sql: str | None = None,
    ) -> SQLDraft:
        if self.mode == "offline":
            raise LLMError("离线模式只执行已匹配的查询模板")
        if self.mock:
            draft = self._mock.generate_sql(
                question, schema, category, dialect, format_history(history), error_feedback
            )
            prompt = estimate_tokens(schema) + estimate_tokens(question) + 350
            completion = estimate_tokens(draft.sql) + 120
            draft.usage = Usage(prompt, completion, prompt + completion)
            return draft

        system = SQL_SYSTEM.format(dialect=dialect, max_rows=self.settings.sql_max_rows)
        if error_feedback and previous_sql:
            user = SQL_REPAIR_USER.format(
                sql=previous_sql, error=error_feedback, schema=schema, question=question
            )
            messages = [{"role": "system", "content": system},
                        {"role": "user", "content": user}]
        else:
            user = SQL_USER.format(
                schema=schema, question=question, category=category,
                history_block=format_history(history),
            )
            messages = [{"role": "system", "content": system},
                        {"role": "user", "content": user}]

        data, resp = await self.client.chat_json(messages, temperature=0.0)
        sql = ""
        explanation = ""
        tables_used: list[str] = []
        confidence = 0.0
        if data:
            sql = str(data.get("sql") or "").strip()
            explanation = str(data.get("explanation") or "").strip()
            raw_tables = data.get("tables_used")
            if isinstance(raw_tables, list):
                tables_used = [str(t) for t in raw_tables]
            try:
                confidence = float(data.get("confidence", 0.0) or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
        if not sql:
            sql = extract_sql(resp.content)
        if not sql:
            raise LLMError("大模型未能生成有效 SQL，请换个问法或补充信息")
        return SQLDraft(
            sql=sql,
            explanation=explanation,
            tables_used=tables_used,
            confidence=confidence,
            usage=resp.usage,
        )

    # ------------------------------------------------------------- summary
    async def summarize_result(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[list],
        row_count: int,
        truncated: bool,
    ) -> tuple[str, Usage]:
        if not self.cloud:
            text = self._mock.summarize_result(
                question, sql, columns, rows, row_count, truncated
            )
            if not self.mock:
                return text, Usage()
            prompt = (
                estimate_tokens(question) + estimate_tokens(sql)
                + estimate_tokens(_preview_table(columns, rows, 20)) + 150
            )
            completion = estimate_tokens(text)
            return text, Usage(prompt, completion, prompt + completion)
        preview_n = min(len(rows), 20)
        messages = [
            {"role": "system", "content": SQL_SUMMARY_SYSTEM},
            {
                "role": "user",
                "content": SQL_SUMMARY_USER.format(
                    question=question,
                    sql=sql[:3000],
                    columns=", ".join(columns),
                    row_count=row_count,
                    truncated=truncated,
                    preview_n=preview_n,
                    preview=_preview_table(columns, rows, preview_n) or "（无数据）",
                    facts=_result_facts(columns, rows) or "（单行结果或无对比项）",
                ),
            },
        ]
        resp = await self.client.chat(messages, temperature=0.2, max_tokens=500)
        text = resp.content or "查询已完成。"
        return text, resp.usage

    # ------------------------------------------------------------- RAG
    async def answer_with_context(
        self, question: str, contexts: list[RetrievedContext]
    ) -> tuple[str, Usage]:
        if not contexts:
            return "知识库中未找到相关依据，建议补充文档或换个问法。", Usage()
        if not self.cloud:
            text = self._mock.answer_with_context(question, contexts)
            if not self.mock:
                return text, Usage()
            prompt = estimate_tokens(question) + sum(
                estimate_tokens(c.text) for c in contexts
            ) + 150
            completion = estimate_tokens(text)
            return text, Usage(prompt, completion, prompt + completion)
        context_text = "\n\n".join(
            f"[{i}] 来源：{c.title}（{c.source}）\n{c.text}"
            for i, c in enumerate(contexts, start=1)
        )
        messages = [
            {"role": "system", "content": RAG_SYSTEM},
            {"role": "user", "content": RAG_USER.format(context=context_text, question=question)},
        ]
        resp = await self.client.chat(messages, temperature=0.2, max_tokens=800)
        return resp.content or "知识库中未找到相关依据。", resp.usage

    async def chitchat(self, question: str) -> tuple[str, Usage]:
        if not self.cloud:
            text = self._mock.chitchat(question)
            if not self.mock:
                return text, Usage()
            prompt = estimate_tokens(question) + 100
            completion = estimate_tokens(text)
            return text, Usage(prompt, completion, prompt + completion)
        resp = await self.client.chat(
            [{"role": "system", "content": CHITCHAT_SYSTEM},
             {"role": "user", "content": question}],
            temperature=0.3,
            max_tokens=200,
        )
        return resp.content or self._mock.chitchat(question), resp.usage

    # ------------------------------------------------------------- analysis
    async def analyze_sql(
        self, sql: str, plan: str, schema: str, issues: list[str]
    ) -> tuple[dict | None, Usage]:
        if not self.cloud:
            return None, Usage()
        messages = [
            {"role": "system", "content": SQL_ANALYSIS_SYSTEM},
            {
                "role": "user",
                "content": SQL_ANALYSIS_USER.format(
                    sql=sql, plan=plan[:4000], schema=schema[:6000],
                    issues="\n".join(issues) or "无",
                ),
            },
        ]
        data, resp = await self.client.chat_json(messages, temperature=0.1, max_tokens=800)
        return data, resp.usage

    # ------------------------------------------------------------- agent
    async def agent_chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        if not self.cloud:
            raise LLMError("Agent 工具调用需要配置云端模型")
        return await self.client.chat(messages, tools=tools, tool_choice="auto")
