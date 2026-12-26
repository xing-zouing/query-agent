"""FastAPI 依赖：上下文、用户标识、管理鉴权。"""
from __future__ import annotations

import re

from fastapi import Depends, HTTPException, Request

from app.auth.service import AuthUser
from app.context import AppContext

_USER_RE = re.compile(r"[^\w\-.@]")


def get_context(request: Request) -> AppContext:
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:  # pragma: no cover - 启动失败时的兜底
        raise HTTPException(status_code=503, detail="服务尚未初始化")
    return ctx


def sanitize_user_id(raw: str | None) -> str:
    value = _USER_RE.sub("", (raw or "").strip())[:64]
    return value or "anonymous"


def resolve_user_id(request: Request, body_user_id: str | None = None) -> str:
    header = request.headers.get("X-User-ID")
    user_id = sanitize_user_id(body_user_id or header)
    if get_context(request).auth.username_exists(user_id):
        return f"guest:{user_id}"
    return user_id


def get_bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    token = header[7:].strip()
    return token or None


def get_optional_user(
    request: Request, ctx: AppContext = Depends(get_context)
) -> AuthUser | None:
    if not ctx.settings.auth_enabled:
        return None
    token = get_bearer_token(request)
    if not token:
        return None
    return ctx.auth.resolve_token(token)


def get_read_user(
    ctx: AppContext = Depends(get_context),
    user: AuthUser | None = Depends(get_optional_user),
) -> AuthUser | None:
    if ctx.settings.auth_require_read and user is None:
        raise HTTPException(
            status_code=401,
            detail="当前环境要求登录后才能查询",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def require_editor(user: AuthUser | None = Depends(get_optional_user)) -> AuthUser:
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="请先登录公司内部账号",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_editor:
        raise HTTPException(status_code=403, detail="当前账号没有数据修改权限")
    return user


def require_admin(
    request: Request,
    ctx: AppContext = Depends(get_context),
    user: AuthUser | None = Depends(get_optional_user),
) -> None:
    token = ctx.settings.admin_token.strip()
    if token:
        if request.headers.get("X-Admin-Token", "") == token:
            return
        if user and user.is_admin:
            return
        raise HTTPException(status_code=403, detail="缺少或错误的管理员令牌")
    if ctx.settings.auth_enabled:
        if user and user.is_admin:
            return
        raise HTTPException(status_code=403, detail="需要管理员账号")
    # 既未配置 ADMIN_TOKEN 且认证关闭时，保持本地开发可用
    return
