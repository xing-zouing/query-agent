from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.api.deps import (
    get_bearer_token,
    get_context,
    get_optional_user,
    require_admin,
)
from app.api.schemas import CreateUserRequest, LoginRequest, LoginResponse
from app.auth.service import AuthUser
from app.context import AppContext

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=LoginResponse, summary="登录获取 Bearer Token")
async def login(payload: LoginRequest, ctx: AppContext = Depends(get_context)) -> dict:
    user = await run_in_threadpool(
        ctx.auth.authenticate, payload.username, payload.password
    )
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="用户名或密码错误",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token, expires_at = await run_in_threadpool(ctx.auth.issue_token, user)
    return {
        "token": token,
        "token_type": "bearer",
        "expires_at": expires_at,
        "user": user.to_dict(),
    }


@router.post("/logout", summary="注销当前 Token")
async def logout(
    request: Request,
    ctx: AppContext = Depends(get_context),
    _user: AuthUser | None = Depends(get_optional_user),
) -> dict:
    token = get_bearer_token(request)
    if token:
        await run_in_threadpool(ctx.auth.revoke_token, token)
    return {"ok": True}


@router.get("/me", summary="当前登录用户")
async def me(user: AuthUser | None = Depends(get_optional_user)) -> dict:
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    return user.to_dict()


@router.get("/users", summary="用户列表（管理员）",
            dependencies=[Depends(require_admin)])
async def list_users(ctx: AppContext = Depends(get_context)) -> dict:
    return {"users": await run_in_threadpool(ctx.auth.list_users)}


@router.post("/users", summary="创建账号（管理员）",
             dependencies=[Depends(require_admin)])
async def create_user(
    payload: CreateUserRequest,
    ctx: AppContext = Depends(get_context),
) -> dict:
    user = await run_in_threadpool(
        ctx.auth.create_user, payload.username, payload.password, payload.role
    )
    return {"user": user.to_dict()}
