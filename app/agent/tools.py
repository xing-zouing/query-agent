"""Agent 工具：schema 检索、SQL 执行/解释、知识库检索。"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from starlette.concurrency import run_in_threadpool

from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.db.executor import ExecutionResult, PlanAnalysis, SQLExecutor
from app.db.schema import SchemaCatalog
from app.db.schema_index import SchemaIndex
from app.rag.knowledge_base import KnowledgeBase
from app.text2sql.optimizer import SQLOptimizer
from app.text2sql.templates import TemplateRegistry
from app.llm.types import RetrievedContext

logger = get_logger(__name__)

DATA_AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_sql_templates",
            "description": (
                "检索受控 SQL 模板。高频问题应优先使用模板而不是手写 SQL。"
                "返回模板名称、说明、参数定义、可选值和示例。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "用自然语言描述你要查的内容，例如：大区销售额、每月趋势、库存",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql_template",
            "description": (
                "运行受控 SQL 模板：按模板定义填写参数，系统会校验、渲染并只读执行，"
                "返回结果预览。模板能覆盖问题时不要改用 execute_sql。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "template": {"type": "string", "description": "模板名称"},
                    "params": {
                        "type": "object",
                        "description": "模板参数对象，例如 {\"status\":\"completed\",\"year\":2025}",
                    },
                },
                "required": ["template"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_schema",
            "description": "按自然语言检索相关业务表，返回表结构、字段含义、行数与枚举值。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要检索的业务对象或指标描述"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": (
                "执行一条只读 SELECT/WITH 查询并返回结果预览。系统会强制只读、自动加 LIMIT。"
                "报错时请根据错误信息修正 SQL 后重试。诊断查询完成后，记得调用 finalize_answer 提交最终 SQL。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "SQLite/MySQL 方言的单条 SELECT 语句"}
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finalize_answer",
            "description": (
                "完成分析后必须调用：传入最终要展示给用户的只读 SQL。"
                "系统会重新执行该 SQL，并以它的返回结果生成正式结论。不要只在文本里结束。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "最终回答所依据的单条 SELECT/WITH SQL"}
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "explain_sql",
            "description": "查看 SQL 执行计划并获取索引/改写建议。",
            "parameters": {
                "type": "object",
                "properties": {"sql": {"type": "string"}},
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "检索企业知识库（制度、产品资料、指标口径等），返回带来源的片段。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 8},
                },
                "required": ["query"],
            },
        },
    },
]


@dataclass
class ToolEvent:
    name: str
    arguments: dict[str, Any]
    ok: bool
    elapsed_ms: int
    result_preview: str = ""


@dataclass
class ToolRuntime:
    catalog: SchemaCatalog
    schema_index: SchemaIndex
    knowledge: KnowledgeBase
    executor: SQLExecutor
    optimizer: SQLOptimizer
    templates: TemplateRegistry
    allowed_tables: list[str] = field(default_factory=list)
    last_execution: ExecutionResult | None = None
    last_sql: str = ""
    last_plan: PlanAnalysis | None = None
    last_analysis: Any = None
    last_template: dict[str, Any] | None = None
    finalized: bool = False
    events: list[ToolEvent] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        started = time.perf_counter()
        ok = True
        try:
            if name == "list_sql_templates":
                result = self._list_sql_templates(str(arguments.get("query") or ""))
            elif name == "run_sql_template":
                result = await self._run_sql_template(
                    str(arguments.get("template") or ""),
                    arguments.get("params") or {},
                )
            elif name == "search_schema":
                result = self._search_schema(str(arguments.get("query") or ""))
            elif name == "execute_sql":
                result = await self._execute_sql(str(arguments.get("sql") or ""))
            elif name == "finalize_answer":
                result = await self._finalize_answer(str(arguments.get("sql") or ""))
            elif name == "explain_sql":
                result = self._explain_sql(str(arguments.get("sql") or ""))
            elif name == "search_knowledge":
                result = self._search_knowledge(
                    str(arguments.get("query") or ""),
                    int(arguments.get("top_k") or 4),
                )
            else:
                ok = False
                result = json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)
        except AppError as exc:
            ok = False
            self.errors.append(exc.message)
            result = json.dumps(
                {"error": exc.message, "code": exc.code}, ensure_ascii=False
            )
        except Exception as exc:  # pragma: no cover
            ok = False
            logger.exception("工具执行异常: %s", name)
            self.errors.append(str(exc))
            result = json.dumps({"error": f"工具执行异常: {exc}"}, ensure_ascii=False)

        elapsed = int((time.perf_counter() - started) * 1000)
        self.events.append(
            ToolEvent(
                name=name,
                arguments=arguments,
                ok=ok,
                elapsed_ms=elapsed,
                result_preview=result[:300],
            )
        )
        return result

    # ------------------------------------------------------------ tools
    def _list_sql_templates(self, query: str) -> str:
        templates = self.templates.summary(
            query, tables=self.allowed_tables, limit=10
        )
        return json.dumps(
            {
                "templates": templates,
                "note": (
                    "候选模板按相关表使用频次与语义相似度排序；"
                    "优先使用 run_sql_template 并严格按参数定义填参；"
                    "模板无法覆盖时再用 execute_sql 手写 SQL。"
                ),
            },
            ensure_ascii=False,
        )

    async def _run_sql_template(self, name: str, params: Any) -> str:
        if not name:
            return json.dumps({"error": "必须提供 template 名称"}, ensure_ascii=False)
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except json.JSONDecodeError:
                return json.dumps({"error": "params 必须是 JSON 对象"}, ensure_ascii=False)
        if not isinstance(params, dict):
            return json.dumps({"error": "params 必须是 JSON 对象"}, ensure_ascii=False)

        rendered = self.templates.render(name, params, self.catalog.dialect)
        result, _safe = await self.executor.execute(rendered.sql)
        await run_in_threadpool(self.templates.record_usage, rendered.template.name)
        self.last_execution = result
        self.last_sql = result.sql
        self.last_template = {
            "name": rendered.template.name,
            "title": rendered.template.title,
            "variant": rendered.variant,
            "params": {k: v for k, v in rendered.params.items() if v not in (None, "")},
            "source": "agent",
        }
        return json.dumps(
            {
                "template": rendered.template.name,
                "params": rendered.params,
                "columns": result.columns,
                "rows": result.rows[:20],
                "row_count": result.row_count,
                "truncated": result.truncated,
                "duration_ms": result.duration_ms,
                "note": "结果最多展示前 20 行；请基于该结果给出结论。",
            },
            ensure_ascii=False,
            default=str,
        )

    def _search_schema(self, query: str) -> str:
        matches = self.schema_index.search(query or "业务数据", top_k=5)
        names: list[str] = []
        for match in matches:
            if match.score >= 0.03 and match.table not in names:
                names.append(match.table)
        if not names:
            names = self.allowed_tables or self.catalog.table_names[:5]
        schema = self.catalog.render(names, include_metrics=False)
        return json.dumps(
            {
                "tables": names,
                "schema": schema,
                "note": "只能使用上述表与字段",
            },
            ensure_ascii=False,
        )

    async def _execute_sql(self, sql: str) -> str:
        if not sql.strip():
            return json.dumps({"error": "SQL 不能为空"}, ensure_ascii=False)
        result, _safe = await self.executor.execute(sql)
        self.last_execution = result
        self.last_sql = result.sql
        self.last_template = None
        return json.dumps(
            {
                "columns": result.columns,
                "rows": result.rows[:20],
                "row_count": result.row_count,
                "truncated": result.truncated,
                "duration_ms": result.duration_ms,
                "note": "最多展示前 20 行；如需完整结果请直接基于预览下结论。",
            },
            ensure_ascii=False,
            default=str,
        )

    async def _finalize_answer(self, sql: str) -> str:
        if not sql.strip():
            return json.dumps({"error": "最终 SQL 不能为空"}, ensure_ascii=False)
        result, _safe = await self.executor.execute(sql)
        self.last_execution = result
        self.last_sql = result.sql
        self.last_template = None
        self.finalized = True
        return json.dumps(
            {
                "finalized": True,
                "columns": result.columns,
                "rows": result.rows[:20],
                "row_count": result.row_count,
                "truncated": result.truncated,
                "note": "已提交最终 SQL；系统将基于该结果生成结论。",
            },
            ensure_ascii=False,
            default=str,
        )

    def _explain_sql(self, sql: str) -> str:
        if not sql.strip():
            return json.dumps({"error": "SQL 不能为空"}, ensure_ascii=False)
        plan = self.executor.explain(sql)
        analysis = self.optimizer.analyze(sql, plan)
        self.last_plan = plan
        self.last_analysis = analysis
        return json.dumps(analysis.to_dict(), ensure_ascii=False, default=str)

    def _search_knowledge(self, query: str, top_k: int = 4) -> str:
        contexts: list[RetrievedContext] = self.knowledge.search(query, top_k=top_k)
        for i, ctx in enumerate(contexts, start=1):
            self.citations.append(
                {
                    "index": i,
                    "source": ctx.source,
                    "title": ctx.title,
                    "score": ctx.score,
                    "snippet": ctx.text[:300],
                }
            )
        return json.dumps(
            {
                "chunks": [
                    {
                        "citation": i,
                        "title": c.title,
                        "source": c.source,
                        "text": c.text[:600],
                        "score": c.score,
                    }
                    for i, c in enumerate(contexts, start=1)
                ]
            },
            ensure_ascii=False,
        )
