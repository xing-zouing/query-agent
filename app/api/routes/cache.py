from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_context, require_admin
from app.api.schemas import CacheInvalidateRequest
from app.context import AppContext

router = APIRouter(prefix="/cache", tags=["cache"])


@router.get("/stats", summary="缓存统计")
async def cache_stats(ctx: AppContext = Depends(get_context)) -> dict:
    return ctx.cache.stats()


@router.get("/entries", summary="最近缓存条目")
async def cache_entries(
    category: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: AppContext = Depends(get_context),
) -> dict:
    return {"entries": ctx.cache.recent(category=category, limit=limit)}


@router.post("/invalidate", summary="缓存失效（可按类别）",
             dependencies=[Depends(require_admin)])
async def cache_invalidate(
    payload: CacheInvalidateRequest,
    ctx: AppContext = Depends(get_context),
) -> dict:
    if payload.category:
        removed = ctx.cache.invalidate_category(payload.category)
        return {"mode": "category", "category": payload.category, "removed": removed}
    return {"mode": "all", **ctx.cache.invalidate_all(payload.reason)}


@router.post("/purge", summary="清理过期/孤立缓存", dependencies=[Depends(require_admin)])
async def cache_purge(ctx: AppContext = Depends(get_context)) -> dict:
    return {"removed": ctx.cache.purge_stale()}
