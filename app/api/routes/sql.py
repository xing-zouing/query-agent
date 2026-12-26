from __future__ import annotations

from fastapi import APIRouter, Depends
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_context
from app.api.schemas import SQLAnalyzeRequest
from app.context import AppContext
from app.db.schema import extract_table_names
from app.llm.types import Usage

router = APIRouter(prefix="/sql", tags=["sql"])


@router.post("/analyze", summary="分析 SQL 执行开销并给出优化建议")
async def analyze_sql(
    payload: SQLAnalyzeRequest,
    ctx: AppContext = Depends(get_context),
) -> dict:
    safe = ctx.executor.guard.validate(payload.sql)
    plan = None
    plan_error = None
    try:
        plan = await run_in_threadpool(ctx.executor.explain, safe.sql)
    except Exception as exc:
        plan_error = str(exc)

    analysis = ctx.optimizer.analyze(safe.sql, plan)
    usage = Usage()
    if payload.include_llm and ctx.llm.cloud:
        tables = [
            t for t in extract_table_names(safe.sql) if t in ctx.catalog.tables
        ] or ctx.catalog.table_names
        data, llm_usage = await ctx.llm.analyze_sql(
            safe.sql, plan.summary if plan else "", ctx.catalog.render(tables),
            analysis.issues,
        )
        usage.add(llm_usage)
        if data:
            analysis = ctx.optimizer.analyze(
                safe.sql, plan, llm_data=data
            )

    return {
        "sql": safe.sql,
        "analysis": analysis.to_dict(),
        "plan": plan.summary if plan else "",
        "plan_error": plan_error,
        "usage": usage.to_dict(),
        "llm_mode": ctx.llm.mode,
    }
