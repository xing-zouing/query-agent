from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import text

from app.api.deps import get_context, get_read_user, resolve_user_id
from app.auth.service import AuthUser
from app.context import AppContext
from app.db.engine import get_app_engine, get_business_engine, ping
from app.observability.metrics import get_metrics

router = APIRouter(tags=["system"])

EXAMPLE_QUESTIONS = [
    "统计 2025 年各大区的销售额并排序",
    "最近 12 个月每月的销售额趋势",
    "销售额 Top 10 的产品有哪些？",
    "已完成订单的客单价是多少？",
    "哪些在售产品库存偏低？",
    "公司的退款政策是什么？",
    "GMV 的定义是什么？",
    "介绍一下公司的核心产品",
]


@router.get("/health", summary="健康检查")
async def health(ctx: AppContext = Depends(get_context)) -> dict:
    business_engine = get_business_engine(ctx.settings)
    app_engine = get_app_engine(ctx.settings)
    business_ok, business_msg = ping(business_engine)
    app_ok, app_msg = ping(app_engine)
    vector_ok, vector_msg = ctx.store.health()
    kb = ctx.knowledge.stats()
    return {
        "status": "ok" if business_ok and app_ok and vector_ok else "degraded",
        "version": ctx.settings.app_version,
        "llm_mode": ctx.llm.mode,
        "embedding": ctx.embedder.name,
        "llm_ready": ctx.settings.llm_ready,
        "auth_enabled": ctx.settings.auth_enabled,
        "write_enabled": ctx.settings.write_enabled,
        "write_actions": len(ctx.write_registry.actions),
        "business_db": {
            "dialect": ctx.catalog.dialect,
            "ok": business_ok,
            "message": business_msg,
            "tables": len(ctx.catalog.tables),
        },
        "app_db": {"ok": app_ok, "message": app_msg},
        "vector": {"backend": ctx.store.backend, "ok": vector_ok, "message": vector_msg},
        "knowledge": kb,
        "cache": {"entries": ctx.cache.stats()["entries"]},
    }


@router.get("/meta", summary="前端初始化元信息")
async def meta(ctx: AppContext = Depends(get_context)) -> dict:
    return {
        "app_name": ctx.settings.app_name,
        "version": ctx.settings.app_version,
        "llm_mode": ctx.llm.mode,
        "agent_mode": ctx.settings.agent_mode,
        "dialect": ctx.catalog.dialect,
        "tables": len(ctx.catalog.tables),
        "examples": EXAMPLE_QUESTIONS,
        "cache": {
            "enabled": ctx.settings.cache_enabled,
            "threshold": (
                ctx.settings.cache_similarity_threshold_hash
                if ctx.embedder.name.startswith("hash") else ctx.settings.cache_similarity_threshold
            ),
            "ttl_seconds": ctx.settings.cache_ttl_seconds,
            "backend": ctx.store.backend,
        },
        "rag": {"sources": ctx.knowledge.stats()["source_count"]},
        "auth": {
            "enabled": ctx.settings.auth_enabled,
            "require_read": ctx.settings.auth_require_read,
        },
        "write": {
            "enabled": ctx.settings.write_enabled,
            "actions": len(ctx.write_registry.actions),
        },
    }


@router.get("/schema", summary="查看业务表结构目录")
async def schema(ctx: AppContext = Depends(get_context)) -> dict:
    return {
        "dialect": ctx.catalog.dialect,
        "tables": [t.to_dict() for t in ctx.catalog.tables.values()],
    }


@router.get("/templates", summary="查看受控 SQL 模板目录与使用频次")
async def templates(ctx: AppContext = Depends(get_context)) -> dict:
    return {
        "templates": ctx.templates.summary(),
        "by_table": ctx.templates.top_by_table(limit=10),
        "template_file": str(ctx.settings.template_file),
        "template_first": ctx.settings.template_first,
        "selector_mode": ctx.settings.template_selector_mode,
    }


@router.get("/metrics", summary="运行指标（缓存命中率 / token 节省 / 延迟）")
async def metrics(ctx: AppContext = Depends(get_context)) -> dict:
    app_engine = get_app_engine(ctx.settings)
    data = get_metrics(app_engine)
    data["runtime"] = {
        "active": ctx.gate.active,
        "waiting": ctx.gate.waiting,
        "max_concurrency": ctx.settings.llm_max_concurrency,
        "rate_limit_users": ctx.limiter.snapshot()["users"],
        "rw_lock": ctx.rw_lock.snapshot(),
        "write_enabled": ctx.settings.write_enabled,
    }
    data["cache"] = ctx.cache.stats()
    data["knowledge"] = ctx.knowledge.stats()
    data["llm_mode"] = ctx.llm.mode
    return data


@router.delete("/sessions/{session_id}", summary="删除当前用户的会话历史")
async def delete_session(
    session_id: str,
    request: Request,
    user: AuthUser | None = Depends(get_read_user),
    ctx: AppContext = Depends(get_context),
) -> dict:
    user_id = user.username if user else resolve_user_id(request)
    with get_app_engine(ctx.settings).begin() as conn:
        result = conn.execute(
            text(
                "DELETE FROM chat_messages WHERE session_id = :sid AND user_id = :uid"
            ),
            {"sid": session_id[:64], "uid": user_id},
        )
    return {"session_id": session_id, "deleted": int(result.rowcount or 0)}


@router.get("/sessions/{session_id}", summary="获取会话历史")
async def session_messages(
    session_id: str,
    request: Request,
    user_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthUser | None = Depends(get_read_user),
    ctx: AppContext = Depends(get_context),
) -> dict:
    owner = user.username if user else resolve_user_id(request, user_id)
    with get_app_engine(ctx.settings).connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, role, content, created_at FROM chat_messages "
                "WHERE session_id = :sid AND user_id = :uid ORDER BY id ASC LIMIT :limit"
            ),
            {"sid": session_id[:64], "uid": owner, "limit": limit},
        ).mappings().all()
    return {
        "session_id": session_id,
        "messages": [dict(r) for r in rows],
    }
