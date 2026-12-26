from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_context, require_admin, require_editor
from app.api.schemas import WriteConfirmRequest, WriteRejectRequest
from app.auth.service import AuthUser
from app.context import AppContext

router = APIRouter(prefix="/write", tags=["write"])


@router.get("/actions", summary="可用的受控写操作")
async def list_actions(ctx: AppContext = Depends(get_context)) -> dict:
    return {
        "enabled": ctx.settings.write_enabled,
        "actions": ctx.write_registry.list_actions(),
    }


@router.post("/confirm", summary="确认并执行写操作提案")
async def confirm_write(
    payload: WriteConfirmRequest,
    user: AuthUser = Depends(require_editor),
    ctx: AppContext = Depends(get_context),
) -> dict:
    return await ctx.write_service.confirm(payload.proposal_id, user)


@router.post("/reject", summary="取消写操作提案")
async def reject_write(
    payload: WriteRejectRequest,
    user: AuthUser = Depends(require_editor),
    ctx: AppContext = Depends(get_context),
) -> dict:
    return await ctx.write_service.reject(payload.proposal_id, user)


@router.get("/audit", summary="写操作审计日志（管理员）",
            dependencies=[Depends(require_admin)])
async def write_audit(
    limit: int = Query(default=20, ge=1, le=100),
    ctx: AppContext = Depends(get_context),
) -> dict:
    return {"items": await run_in_threadpool(ctx.write_service.list_audit, limit)}
