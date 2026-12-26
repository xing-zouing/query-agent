"""Agent 编排：意图路由、语义缓存、Text-to-SQL / 工具调用、RAG、SQL 分析。"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine
from starlette.concurrency import run_in_threadpool

from app.agent.intent import HybridIntentClassifier, Intent, IntentResult, is_contextual_question
from app.agent.runner import run_tool_agent
from app.agent.tools import DATA_AGENT_TOOLS, ToolRuntime
from app.auth.service import AuthUser
from app.cache.semantic_cache import SemanticCache
from app.core.config import Settings, get_settings
from app.core.exceptions import AppError, QueryTimeoutError
from app.core.limits import ConcurrencyGate, TokenBucketRateLimiter
from app.core.logging import get_logger, request_id_var
from app.db.executor import ExecutionResult, SQLExecutor
from app.db.schema import METRIC_DEFINITIONS, SchemaCatalog
from app.db.schema_index import SchemaIndex
from app.llm.prompts import AGENT_SYSTEM, AGENT_USER
from app.llm.service import LLMService, format_history
from app.llm.types import SQLDraft, Usage
from app.observability.metrics import record_event
from app.rag.knowledge_base import KnowledgeBase
from app.text2sql.generator import SQLGenerator
from app.text2sql.optimizer import SQLAnalysis, SQLOptimizer
from app.text2sql.templates import TemplateRegistry, TemplateSelector
from app.write.service import WriteService

logger = get_logger(__name__)


@dataclass
class TraceEvent:
    type: str
    title: str
    detail: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "title": self.title,
            "detail": self.detail,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass
class ChatResult:
    request_id: str
    session_id: str
    intent: dict[str, Any]
    answer: str
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    citations: list[dict[str, Any]] = field(default_factory=list)
    cache: dict[str, Any] = field(default_factory=dict)
    template: dict[str, Any] | None = None
    write_proposal: dict[str, Any] | None = None
    analysis: dict[str, Any] | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    elapsed_ms: int = 0
    error: str | None = None
    llm_mode: str = "mock"
    data_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "intent": self.intent,
            "answer": self.answer,
            "sql": self.sql,
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
            "citations": self.citations,
            "cache": self.cache,
            "template": self.template,
            "write_proposal": self.write_proposal,
            "analysis": self.analysis,
            "trace": self.trace,
            "usage": self.usage,
            "elapsed_ms": self.elapsed_ms,
            "error": self.error,
            "llm_mode": self.llm_mode,
            "data_version": self.data_version,
        }


@dataclass
class PipelineOutcome:
    draft: SQLDraft | None
    execution: ExecutionResult | None
    usage: Usage
    error: str | None = None


class Orchestrator:
    def __init__(
        self,
        *,
        settings: Settings,
        llm: LLMService,
        catalog: SchemaCatalog,
        schema_index: SchemaIndex,
        knowledge: KnowledgeBase,
        cache: SemanticCache,
        executor: SQLExecutor,
        optimizer: SQLOptimizer,
        generator: SQLGenerator,
        templates: TemplateRegistry,
        template_selector: TemplateSelector,
        write_service: WriteService,
        classifier: HybridIntentClassifier,
        limiter: TokenBucketRateLimiter,
        gate: ConcurrencyGate,
        app_engine: Engine,
    ):
        self.settings = settings
        self.llm = llm
        self.catalog = catalog
        self.schema_index = schema_index
        self.knowledge = knowledge
        self.cache = cache
        self.executor = executor
        self.optimizer = optimizer
        self.generator = generator
        self.templates = templates
        self.template_selector = template_selector
        self.write_service = write_service
        self.classifier = classifier
        self.limiter = limiter
        self.gate = gate
        self.app_engine = app_engine

    # ------------------------------------------------------------ public
    async def handle(
        self,
        question: str,
        *,
        user_id: str = "anonymous",
        session_id: str | None = None,
        use_cache: bool = True,
        debug: bool = False,
        user: AuthUser | None = None,
    ) -> ChatResult:
        started = time.perf_counter()
        question = (question or "").strip()
        if not question:
            raise AppError("问题不能为空", status_code=400)
        if len(question) > self.settings.max_question_chars:
            raise AppError(
                f"问题过长（最多 {self.settings.max_question_chars} 字）", status_code=400
            )

        session_id = (session_id or f"s_{uuid.uuid4().hex[:16]}")[:64]
        if user is not None:
            user_id = user.username
        request_id = request_id_var.get()
        await self.limiter.acquire(user_id)

        trace: list[TraceEvent] = []
        usage = Usage()
        intent_result = IntentResult(Intent.CLARIFY, reason="未识别")
        cache_info: dict[str, Any] = {
            "enabled": self.settings.cache_enabled,
            "hit": False,
            "saved_tokens": 0,
        }
        result: ChatResult | None = None
        error_message: str | None = None

        async with self.gate:
            history = self._load_history(session_id, user_id)
            t_intent = time.perf_counter()
            intent_result = await self.classifier.classify(question, history=history)
            if intent_result.usage:
                usage.add(intent_result.usage)
            trace.append(
                TraceEvent(
                    "intent",
                    "意图识别",
                    f"{intent_result.intent.value} · {intent_result.category} · "
                    f"置信度 {intent_result.confidence:.2f} · {intent_result.method}",
                    int((time.perf_counter() - t_intent) * 1000),
                )
            )
            try:
                if intent_result.intent == Intent.CLARIFY:
                    result = self._clarify_result(question, session_id, intent_result)
                elif intent_result.intent == Intent.CHITCHAT:
                    answer, u = await self.llm.chitchat(question)
                    usage.add(u)
                    result = ChatResult(
                        request_id=request_id, session_id=session_id,
                        intent=intent_result.to_dict(), answer=answer,
                    )
                elif intent_result.intent == Intent.KNOWLEDGE_QA:
                    result, u = await self._handle_knowledge(
                        question, session_id, intent_result, trace
                    )
                    usage.add(u)
                elif intent_result.intent == Intent.DATA_UPDATE:
                    result = await self._handle_write(
                        question, session_id, intent_result, trace, user
                    )
                else:
                    result, extra_usage, cache_info = await self._handle_data(
                        question, session_id, user_id, intent_result, history,
                        trace, use_cache,
                    )
                    usage.add(extra_usage)
            except AppError as exc:
                error_message = exc.message
                logger.warning("问答处理失败: %s", exc.message)
                result = ChatResult(
                    request_id=request_id,
                    session_id=session_id,
                    intent=intent_result.to_dict(),
                    answer=f"处理失败：{exc.message}",
                    error=exc.message,
                )
            except Exception as exc:  # pragma: no cover - 未预期异常
                error_message = str(exc)
                logger.exception("问答处理异常")
                result = ChatResult(
                    request_id=request_id,
                    session_id=session_id,
                    intent=intent_result.to_dict(),
                    answer="处理失败：服务内部错误，请稍后重试。",
                    error=str(exc),
                )

        assert result is not None
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        result.trace = [e.to_dict() for e in trace]
        result.usage = usage.to_dict()
        result.elapsed_ms = elapsed_ms
        result.llm_mode = self.llm.mode
        result.cache = cache_info
        result.data_version = (
            self.cache.current_data_version() if self.settings.cache_enabled else None
        )
        result.trace.append(
            TraceEvent("done", "请求完成", f"总耗时 {elapsed_ms}ms", elapsed_ms).to_dict()
        )

        if result.error is None:
            self._save_message(session_id, user_id, "user", question)
            self._save_message(session_id, user_id, "assistant", result.answer)

        record_event(
            self.app_engine,
            request_id=request_id,
            user_id=user_id,
            session_id=session_id,
            intent=str(result.intent["intent"]),
            category=intent_result.category,
            cache_hit=bool(cache_info.get("hit")),
            sql=result.sql,
            duration_ms=elapsed_ms,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            saved_tokens=int(cache_info.get("saved_tokens") or 0),
            error=result.error or error_message,
        )
        return result

    # ------------------------------------------------------------ branches
    async def _handle_write(
        self,
        question: str,
        session_id: str,
        intent: IntentResult,
        trace: list[TraceEvent],
        user: AuthUser | None,
    ) -> ChatResult:
        if not self.settings.write_enabled:
            trace.append(TraceEvent("write", "写操作已禁用", "配置 WRITE_ENABLED=false"))
            return ChatResult(
                request_id=request_id_var.get(),
                session_id=session_id,
                intent=intent.to_dict(),
                answer="当前环境未启用数据库写操作。",
            )
        if user is None:
            trace.append(TraceEvent("write", "写操作被拒绝", "未登录"))
            return ChatResult(
                request_id=request_id_var.get(),
                session_id=session_id,
                intent=intent.to_dict(),
                answer=(
                    "数据更新需要登录公司内部账号，且账号需具备 editor/admin 权限。"
                    "只读查询不需要登录，仍然可以正常使用。"
                ),
            )
        if not user.is_editor:
            trace.append(TraceEvent("write", "写操作被拒绝", f"{user.username} 角色为 viewer"))
            return ChatResult(
                request_id=request_id_var.get(),
                session_id=session_id,
                intent=intent.to_dict(),
                answer="当前账号只有查询权限，不能修改数据库。请联系管理员开通 editor 权限。",
            )
        try:
            proposal = await self.write_service.propose(question, user)
        except AppError as exc:
            trace.append(TraceEvent("write", "无法生成写提案", exc.message[:180]))
            return ChatResult(
                request_id=request_id_var.get(),
                session_id=session_id,
                intent=intent.to_dict(),
                answer=f"无法生成写操作提案：{exc.message}",
                error=exc.message,
            )
        trace.append(
            TraceEvent(
                "write",
                "生成写操作提案",
                f"{proposal['title']} · {proposal['action']} · 待确认",
            )
        )
        return ChatResult(
            request_id=request_id_var.get(),
            session_id=session_id,
            intent=intent.to_dict(),
            answer=(
                f"已生成写操作提案：{proposal['title']}。"
                "请核对参数和 SQL 预览后点击「确认执行」；提案在有效期内只能执行一次。"
            ),
            write_proposal=proposal,
        )

    def _clarify_result(
        self, question: str, session_id: str, intent: IntentResult
    ) -> ChatResult:
        answer = (
            "我还不能确定你的需求。请补充具体业务对象和时间范围，例如：\n"
            "· 数据查询：“统计 2025 年各大区的销售额”\n"
            "· 知识问答：“公司的退款政策是什么？”"
        )
        return ChatResult(
            request_id=request_id_var.get(), session_id=session_id,
            intent=intent.to_dict(), answer=answer,
        )

    async def _handle_knowledge(
        self,
        question: str,
        session_id: str,
        intent: IntentResult,
        trace: list[TraceEvent],
    ) -> tuple[ChatResult, Usage]:
        t0 = time.perf_counter()
        contexts = self.knowledge.search(question)
        trace.append(
            TraceEvent(
                "knowledge",
                "知识库检索",
                f"命中 {len(contexts)} 个片段"
                + (f"：{', '.join(c.source for c in contexts[:3])}" if contexts else ""),
                int((time.perf_counter() - t0) * 1000),
            )
        )
        answer, usage = await self.llm.answer_with_context(question, contexts)
        citations = [
            {
                "index": i,
                "source": c.source,
                "title": c.title,
                "score": c.score,
                "snippet": c.text[:300],
            }
            for i, c in enumerate(contexts, start=1)
        ]
        return (
            ChatResult(
                request_id=request_id_var.get(),
                session_id=session_id,
                intent=intent.to_dict(),
                answer=answer,
                citations=citations,
            ),
            usage,
        )

    async def _handle_data(
        self,
        question: str,
        session_id: str,
        user_id: str,
        intent: IntentResult,
        history: list[dict[str, str]],
        trace: list[TraceEvent],
        use_cache: bool,
    ) -> tuple[ChatResult, Usage, dict[str, Any]]:
        if not self.catalog.tables:
            raise AppError(
                "业务库尚未初始化，请先在项目根目录运行 `python -m scripts.bootstrap`",  # noqa: E501
                status_code=503,
            )
        cache_info: dict[str, Any] = {
            "enabled": self.settings.cache_enabled,
            "hit": False,
            "saved_tokens": 0,
        }
        contextual = is_contextual_question(question)
        if contextual:
            use_cache = False
            trace.append(TraceEvent("cache", "跳过共享缓存", "当前问题依赖会话上下文"))
        if use_cache and self.executor.rw_lock and self.executor.rw_lock.writer_active:
            use_cache = False
            trace.append(TraceEvent("cache", "跳过共享缓存", "业务写操作进行中"))

        offline = self.llm.mode == "offline"
        selection = None
        rendered = None
        expected_sql = None
        if offline:
            if self.settings.template_first and not contextual:
                selection, _ = await self.template_selector.select(question)
            if selection is None:
                clarification = IntentResult(
                    Intent.CLARIFY, intent.category, reason="离线模板暂未覆盖该问法"
                )
                trace.append(TraceEvent("template", "离线模板未覆盖", clarification.reason))
                return (
                    ChatResult(
                        request_id=request_id_var.get(), session_id=session_id,
                        intent=clarification.to_dict(),
                        answer="本地模式可以查询常用业务报表。请补充明确的指标和时间，"
                               "例如“2025年各大区销售额”。复杂分析可启用云端模型。",
                    ),
                    Usage(),
                    cache_info,
                )
            rendered = self.templates.render(
                selection.template, selection.params, self.catalog.dialect
            )
            expected_sql = self.executor.guard.validate(rendered.sql).sql

        # 1) 语义缓存
        snapshot_version = None
        if use_cache and self.settings.cache_enabled:
            snapshot_version = self.cache.current_data_version()
            t0 = time.perf_counter()
            hit = self.cache.lookup(
                question, intent.category, expected_sql=expected_sql, token_source=self.llm.mode
            )
            if hit:
                entry = hit.entry
                cache_info = hit.info()
                trace.append(
                    TraceEvent(
                        "cache",
                        "语义缓存命中",
                        f"相似度 {hit.similarity:.3f}"
                        + (f" · 历史执行 {hit.saved_tokens} tokens" if hit.saved_tokens else ""),
                        int((time.perf_counter() - t0) * 1000),
                    )
                )
                answer = entry.summary or (
                    f"命中语义缓存，复用历史查询结果：共 {entry.row_count} 行。"
                )
                return (
                    ChatResult(
                        request_id=request_id_var.get(),
                        session_id=session_id,
                        intent=intent.to_dict(),
                        answer=answer,
                        sql=entry.sql,
                        columns=entry.columns,
                        rows=entry.rows,
                        row_count=entry.row_count,
                        truncated=entry.truncated,
                        cache=cache_info,
                    ),
                    Usage(),
                    cache_info,
                )
            trace.append(
                TraceEvent(
                    "cache", "语义缓存未命中",
                    "进入 Text-to-SQL 流程",
                    int((time.perf_counter() - t0) * 1000),
                )
            )

        # 2) 表结构召回
        t0 = time.perf_counter()
        tables = self.schema_index.resolve(question, top_k=self.settings.schema_top_k)
        trace.append(
            TraceEvent(
                "schema",
                "召回业务表",
                "、".join(tables) if tables else "未召回，使用全量表结构",
                int((time.perf_counter() - t0) * 1000),
            )
        )

        usage = Usage()
        sql: str | None = None
        execution: ExecutionResult | None = None
        analysis: SQLAnalysis | None = None
        citations: list[dict[str, Any]] = []
        answer = ""
        template_used: dict[str, Any] | None = None

        # 3) SQL 模板优先：高频问题由模板稳定回答，避免自由生成 SQL 的波动
        if self.settings.template_first and not contextual:
            t0 = time.perf_counter()
            if not offline:
                selection, selection_usage = await self.template_selector.select(question, tables)
                usage.add(selection_usage)
            if selection:
                trace.append(
                    TraceEvent(
                        "template_select",
                        "选择 SQL 模板",
                        f"{selection.template} · 置信度 {selection.confidence:.2f}"
                        f" · {selection.method}",
                        int((time.perf_counter() - t0) * 1000),
                    )
                )
                try:
                    if rendered is None:
                        rendered = self.templates.render(
                            selection.template, selection.params, self.catalog.dialect
                        )
                    execution, _safe = await self.executor.execute(rendered.sql)
                    sql = execution.sql
                    if rendered.template.tables:
                        tables = list(rendered.template.tables)
                    await run_in_threadpool(
                        self.templates.record_usage, rendered.template.name
                    )
                    template_used = {
                        "name": rendered.template.name,
                        "title": rendered.template.title,
                        "variant": rendered.variant,
                        "params": {
                            k: v for k, v in rendered.params.items()
                            if v not in (None, "")
                        },
                        "source": selection.method,
                    }
                    trace.append(
                        TraceEvent(
                            "template_execute",
                            "执行模板 SQL",
                            f"{rendered.template.title} · {execution.row_count} 行"
                            f" · {execution.duration_ms}ms",
                            int((time.perf_counter() - t0) * 1000),
                        )
                    )
                except AppError as exc:
                    if offline:
                        raise
                    trace.append(
                        TraceEvent(
                            "fallback", "模板执行失败",
                            f"{exc.message[:160]}，回退 Agent / 手写 SQL",
                        )
                    )
                    execution = None
                    template_used = None
            else:
                trace.append(
                    TraceEvent("template", "未匹配 SQL 模板", "进入 Agent / 手写 SQL")
                )

        # 4) Agent 或确定性流水线
        use_agent = (
            self.settings.agent_mode == "agent"
            and self.llm.cloud
        )
        if execution is None and use_agent:
            agent_out = await self._run_agent(
                question, tables, intent, history, trace
            )
            usage.add(agent_out["usage"])
            citations = agent_out["citations"]
            execution = agent_out["execution"]
            sql = agent_out["sql"]
            template_used = agent_out.get("template_used") or template_used
            if execution is not None and agent_out.get("answer"):
                # Agent 的自由文本可能引用中间诊断结果；统一按最终 SQL 的实际返回重新生成
                trace.append(
                    TraceEvent(
                        "grounding", "结果校验",
                        "已用最终 SQL 的实际返回结果重新生成结论",
                    )
                )
            if execution is None:
                trace.append(
                    TraceEvent("fallback", "Agent 未完成查询", "回退到确定性 Text-to-SQL 流水线")
                )

        if execution is None:
            outcome = await self._run_pipeline(question, tables, intent, history, trace)
            usage.add(outcome.usage)
            execution = outcome.execution
            sql = outcome.draft.sql if outcome.draft else sql
            if execution is None:
                error = outcome.error or "未能生成可执行的 SQL"
                answer = f"查询失败：{error}"
                return (
                    ChatResult(
                        request_id=request_id_var.get(),
                        session_id=session_id,
                        intent=intent.to_dict(),
                        answer=answer,
                        sql=sql,
                        error=error,
                    ),
                    usage,
                    cache_info,
                )

        # 5) 结果总结
        if not answer.strip():
            t0 = time.perf_counter()
            answer, summary_usage = await self.llm.summarize_result(
                question,
                execution.sql,
                execution.columns,
                execution.rows,
                execution.row_count,
                execution.truncated,
            )
            usage.add(summary_usage)
            trace.append(
                TraceEvent(
                    "summary", "生成结论",
                    f"{execution.row_count} 行结果",
                    int((time.perf_counter() - t0) * 1000),
                )
            )

        # 6) SQL 开销分析
        analysis, analysis_usage = await self._analyze_sql(
            execution.sql, tables, execution.duration_ms
        )
        usage.add(analysis_usage)
        if analysis:
            trace.append(
                TraceEvent(
                    "analysis",
                    "SQL 开销分析",
                    f"问题 {len(analysis.issues)} 个 · 索引建议 {len(analysis.index_suggestions)} 条",
                )
            )

        # 7) 写入缓存
        if use_cache and self.settings.cache_enabled and execution.cache_snapshot_valid:
            cost_tokens = usage.total_tokens
            cache_id = self.cache.store(
                question=question,
                category=intent.category,
                sql=execution.sql,
                columns=execution.columns,
                rows=execution.rows,
                row_count=execution.row_count,
                truncated=execution.truncated,
                cost_tokens=cost_tokens,
                source=self.llm.mode,
                summary=answer,
                tables=execution.tables,
                table_versions=execution.table_versions,
                data_version=snapshot_version,
            )
            cache_info["stored"] = bool(cache_id)
            if cache_id:
                trace.append(
                    TraceEvent(
                        "cache_store", "写入语义缓存",
                        f"id={cache_id}",
                    )
                )

        return (
            ChatResult(
                request_id=request_id_var.get(),
                session_id=session_id,
                intent=intent.to_dict(),
                answer=answer,
                sql=execution.sql,
                columns=execution.columns,
                rows=execution.rows,
                row_count=execution.row_count,
                truncated=execution.truncated,
                citations=citations,
                template=template_used,
                analysis=analysis.to_dict() if analysis else None,
                cache=cache_info,
            ),
            usage,
            cache_info,
        )

    # ------------------------------------------------------------ pipeline
    async def _run_pipeline(
        self,
        question: str,
        tables: list[str],
        intent: IntentResult,
        history: list[dict[str, str]],
        trace: list[TraceEvent],
    ) -> PipelineOutcome:
        usage = Usage()
        draft: SQLDraft | None = None
        try:
            t0 = time.perf_counter()
            draft, draft_usage = await self.generator.draft(
                question, tables, intent.category, history
            )
            usage.add(draft_usage)
            trace.append(
                TraceEvent(
                    "sql", "生成 SQL",
                    f"{draft.explanation or 'Text-to-SQL'}"
                    f"（置信度 {draft.confidence:.2f}）",
                    int((time.perf_counter() - t0) * 1000),
                )
            )
            t0 = time.perf_counter()
            execution, safe = await self.executor.execute(draft.sql)
            trace.append(
                TraceEvent(
                    "execute", "执行 SQL",
                    f"{execution.row_count} 行 · {execution.duration_ms}ms"
                    + (" · 已截断" if execution.truncated else ""),
                    int((time.perf_counter() - t0) * 1000),
                )
            )
            return PipelineOutcome(draft, execution, usage)
        except AppError as exc:
            trace.append(TraceEvent("error", "SQL 流程失败", exc.message[:200]))
            previous_sql = draft.sql if draft else ""
            if not previous_sql and isinstance(exc.details, dict):
                previous_sql = str(exc.details.get("sql") or "")
            if previous_sql and not isinstance(exc, QueryTimeoutError):
                try:
                    t0 = time.perf_counter()
                    repaired, repair_usage = await self.generator.draft(
                        question, tables, intent.category, history,
                        error_feedback=exc.message, previous_sql=previous_sql,
                    )
                    usage.add(repair_usage)
                    trace.append(
                        TraceEvent(
                            "sql_repair", "修正 SQL",
                            f"{repaired.explanation or '根据错误自动修复'}",
                            int((time.perf_counter() - t0) * 1000),
                        )
                    )
                    execution, _ = await self.executor.execute(repaired.sql)
                    return PipelineOutcome(repaired, execution, usage)
                except AppError as exc2:
                    trace.append(TraceEvent("error", "SQL 修正失败", exc2.message[:200]))
                    return PipelineOutcome(draft, None, usage, exc2.message)
            return PipelineOutcome(draft, None, usage, exc.message)

    # ------------------------------------------------------------ agent
    async def _run_agent(
        self,
        question: str,
        tables: list[str],
        intent: IntentResult,
        history: list[dict[str, str]],
        trace: list[TraceEvent],
    ) -> dict[str, Any]:
        runtime = ToolRuntime(
            catalog=self.catalog,
            schema_index=self.schema_index,
            knowledge=self.knowledge,
            executor=self.executor,
            optimizer=self.optimizer,
            templates=self.templates,
            allowed_tables=tables,
        )
        table_hints = self.catalog.render(tables, include_metrics=False)
        messages = [
            {
                "role": "system",
                "content": AGENT_SYSTEM
                + f"\n\n当前数据库方言：{self.catalog.dialect}；单次查询最多返回 "
                f"{self.settings.sql_max_rows} 行。",
            },
            {
                "role": "user",
                "content": AGENT_USER.format(
                    table_hints=table_hints,
                    metrics=METRIC_DEFINITIONS,
                    history=format_history(history) or "（无）",
                    question=question,
                    dialect=self.catalog.dialect,
                ),
            },
        ]
        run = await run_tool_agent(
            self.llm,
            messages,
            DATA_AGENT_TOOLS,
            runtime,
            max_steps=self.settings.llm_max_steps,
        )
        for event in runtime.events:
            args_preview = json.dumps(event.arguments, ensure_ascii=False)[:180]
            trace.append(
                TraceEvent(
                    "tool",
                    f"工具 {event.name} {'✓' if event.ok else '✗'}",
                    f"{args_preview} · {event.elapsed_ms}ms",
                    event.elapsed_ms,
                )
            )
        return {
            "usage": run.usage,
            "execution": runtime.last_execution if runtime.finalized else None,
            "sql": runtime.last_sql if runtime.finalized else None,
            "answer": run.content,
            "citations": runtime.citations,
            "template_used": runtime.last_template if runtime.finalized else None,
        }

    # ------------------------------------------------------------ analysis
    async def _analyze_sql(
        self, sql: str, tables: list[str], duration_ms: int | None
    ) -> tuple[SQLAnalysis | None, Usage]:
        usage = Usage()
        plan = None
        try:
            plan = self.executor.explain(sql)
        except Exception as exc:  # pragma: no cover - EXPLAIN 失败不影响主流程
            logger.debug("EXPLAIN 失败: %s", exc)
        analysis = self.optimizer.analyze(sql, plan, duration_ms=duration_ms)
        if self.settings.enable_llm_sql_analysis and self.llm.cloud:
            try:
                llm_data, llm_usage = await self.llm.analyze_sql(
                    sql,
                    plan.summary if plan else "",
                    self.catalog.render(tables),
                    analysis.issues,
                )
                usage.add(llm_usage)
                if llm_data:
                    analysis = self.optimizer.analyze(
                        sql, plan, duration_ms=duration_ms, llm_data=llm_data
                    )
            except AppError as exc:
                logger.warning("LLM SQL 分析失败: %s", exc)
        return analysis, usage

    # ------------------------------------------------------------ history
    def _load_history(self, session_id: str, user_id: str) -> list[dict[str, str]]:
        limit = max(2, self.settings.history_turns * 2)
        try:
            with self.app_engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT role, content FROM chat_messages "
                        "WHERE session_id = :sid AND user_id = :uid "
                        "ORDER BY id DESC LIMIT :limit"
                    ),
                    {"sid": session_id, "uid": user_id, "limit": limit},
                ).mappings().all()
            return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
        except Exception as exc:  # pragma: no cover
            logger.debug("读取会话历史失败: %s", exc)
            return []

    def _save_message(self, session_id: str, user_id: str, role: str, content: str) -> None:
        try:
            with self.app_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO chat_messages (session_id, user_id, role, content, "
                        "created_at) VALUES (:sid, :uid, :role, :content, :ts)"
                    ),
                    {
                        "sid": session_id,
                        "uid": user_id,
                        "role": role,
                        "content": content[:8000],
                        "ts": time.time(),
                    },
                )
        except Exception as exc:  # pragma: no cover
            logger.debug("保存会话消息失败: %s", exc)
