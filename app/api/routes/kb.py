from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_context, require_admin
from app.api.schemas import KBIngestRequest
from app.context import AppContext

router = APIRouter(prefix="/kb", tags=["knowledge-base"])


@router.get("/stats", summary="知识库统计")
async def kb_stats(ctx: AppContext = Depends(get_context)) -> dict:
    return ctx.knowledge.stats()


@router.get("/search", summary="检索知识库")
async def kb_search(
    q: str = Query(..., min_length=1, max_length=500),
    top_k: int = Query(default=4, ge=1, le=10),
    ctx: AppContext = Depends(get_context),
) -> dict:
    contexts = ctx.knowledge.search(q, top_k=top_k)
    return {
        "query": q,
        "results": [
            {
                "source": c.source,
                "title": c.title,
                "score": c.score,
                "snippet": c.text[:400],
            }
            for c in contexts
        ],
    }


@router.get("/frequent", summary="高频检索片段")
async def kb_frequent(
    limit: int = Query(default=10, ge=1, le=50),
    ctx: AppContext = Depends(get_context),
) -> dict:
    return {"items": ctx.knowledge.frequent(limit)}


@router.post("/ingest", summary="重新摄入知识库", dependencies=[Depends(require_admin)])
async def kb_ingest(
    payload: KBIngestRequest,
    ctx: AppContext = Depends(get_context),
) -> dict:
    paths = payload.paths
    if paths:
        root = Path(ctx.settings.rag_dir).resolve()
        for raw in paths:
            candidate = Path(raw).resolve()
            if candidate != root and root not in candidate.parents:
                raise HTTPException(
                    status_code=400,
                    detail=f"仅允许摄入 RAG_DIR 目录内的文件: {raw}",
                )
        report = await run_in_threadpool(ctx.knowledge.ingest_paths, paths)
    else:
        report = await run_in_threadpool(ctx.knowledge.ingest_dir)
    return report.to_dict()


@router.post("/cleanup", summary="清洗知识库（缺失文件/重复片段）",
             dependencies=[Depends(require_admin)])
async def kb_cleanup(ctx: AppContext = Depends(get_context)) -> dict:
    return await run_in_threadpool(ctx.knowledge.cleanup)
