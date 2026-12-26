"""Text-to-SQL 生成器：Prompt 组装 + 输出校验。"""
from __future__ import annotations

from app.core.config import Settings, get_settings
from app.core.exceptions import SQLValidationError
from app.core.logging import get_logger
from app.db.executor import SQLGuard
from app.db.schema import SchemaCatalog
from app.llm.service import LLMService
from app.llm.types import SQLDraft, Usage

logger = get_logger(__name__)


class SQLGenerator:
    def __init__(
        self,
        llm: LLMService,
        catalog: SchemaCatalog,
        guard: SQLGuard,
        settings: Settings | None = None,
    ):
        self.llm = llm
        self.catalog = catalog
        self.guard = guard
        self.settings = settings or get_settings()

    def schema_text(self, tables: list[str]) -> str:
        return self.catalog.render(tables)

    async def draft(
        self,
        question: str,
        tables: list[str],
        category: str,
        history: list[dict[str, str]] | None = None,
        *,
        error_feedback: str | None = None,
        previous_sql: str | None = None,
    ) -> tuple[SQLDraft, Usage]:
        schema = self.schema_text(tables)
        draft = await self.llm.generate_sql(
            question=question,
            schema=schema,
            category=category,
            dialect=self.catalog.dialect,
            history=history,
            error_feedback=error_feedback,
            previous_sql=previous_sql,
        )
        # 生成即校验，避免把危险 SQL 送去执行；附带原始 SQL 供上层修复
        try:
            safe = self.guard.validate(draft.sql)
        except SQLValidationError as exc:
            exc.details = {"sql": draft.sql}
            raise
        draft.sql = safe.sql
        logger.info(
            "sql drafted (tables=%s, confidence=%.2f, limited=%s)",
            tables, draft.confidence, safe.was_limited,
        )
        return draft, draft.usage
