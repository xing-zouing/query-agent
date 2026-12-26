from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.api.deps import get_context, get_read_user, resolve_user_id
from app.api.schemas import ChatRequest, ChatResponse
from app.auth.service import AuthUser
from app.context import AppContext

router = APIRouter(tags=["chat"])


@router.post("/chat", response_model=ChatResponse, summary="对话式数据查询 / 知识问答")
async def chat(
    payload: ChatRequest,
    request: Request,
    ctx: AppContext = Depends(get_context),
    user: AuthUser | None = Depends(get_read_user),
) -> dict:
    user_id = user.username if user else resolve_user_id(request, payload.user_id)
    result = await ctx.orchestrator.handle(
        payload.message,
        user_id=user_id,
        session_id=payload.session_id,
        use_cache=payload.use_cache,
        debug=payload.debug,
        user=user,
    )
    return result.to_dict()
