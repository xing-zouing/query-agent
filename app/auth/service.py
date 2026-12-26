"""公司内部账号、角色与 Bearer Token 认证。

角色：
- viewer：只读（当前读接口默认开放，登录后可用于审计/限流身份）
- editor：可以提交写操作提案并确认执行
- admin：editor 权限 + 管理接口

密码使用 scrypt + 随机盐存储；Token 只保存 SHA-256 哈希。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError, RateLimitError
from app.core.logging import get_logger

logger = get_logger(__name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
ROLES = {"viewer", "editor", "admin"}
ROLE_WEIGHT = {"viewer": 0, "editor": 1, "admin": 2}
_LOGIN_WINDOW = 300.0
_LOGIN_MAX_FAILURES = 5


@dataclass(frozen=True)
class AuthUser:
    id: int
    username: str
    role: str

    @property
    def is_editor(self) -> bool:
        return self.role in {"editor", "admin"}

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def to_dict(self) -> dict:
        return {"id": self.id, "username": self.username, "role": self.role}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32
    )
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = encoded.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthService:
    def __init__(self, app_engine: Engine, settings: Settings | None = None):
        self.engine = app_engine
        self.settings = settings or get_settings()
        self._failure_lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}

    # ------------------------------------------------------------ bootstrap
    def ensure_bootstrap_admin(self) -> tuple[str, str] | None:
        if not self.settings.auth_enabled:
            return None
        with self.engine.connect() as conn:
            count = int(conn.execute(text("SELECT COUNT(*) FROM app_users")).scalar() or 0)
        if count > 0:
            return None

        username = (self.settings.bootstrap_admin_username or "admin").strip()
        password = self.settings.bootstrap_admin_password or secrets.token_urlsafe(12)
        self.create_user(username, password, "admin")
        if not self.settings.bootstrap_admin_password:
            logger.warning(
                "已创建初始管理员 %s，随机密码：%s（请登录后尽快修改）",
                username, password,
            )
        else:
            logger.info("已创建初始管理员 %s（密码来自 BOOTSTRAP_ADMIN_PASSWORD）", username)
        return username, password

    # ------------------------------------------------------------ users
    def username_exists(self, username: str) -> bool:
        with self.engine.connect() as conn:
            return conn.execute(
                text("SELECT 1 FROM app_users WHERE username = :username"),
                {"username": username},
            ).first() is not None

    def create_user(self, username: str, password: str, role: str = "viewer") -> AuthUser:
        if self.settings and not self.settings.auth_enabled:
            raise AppError("认证未启用", status_code=400)
        username = (username or "").strip()
        if not USERNAME_RE.match(username):
            raise AppError("用户名需为 3-32 位字母、数字、下划线、点或短横线", status_code=400)
        if len(password or "") < 8:
            raise AppError("密码至少 8 位", status_code=400)
        if role not in ROLES:
            raise AppError(f"角色必须是: {', '.join(sorted(ROLES))}", status_code=400)

        now = time.time()
        with self.engine.begin() as conn:
            exists = conn.execute(
                text("SELECT id FROM app_users WHERE username = :u"), {"u": username}
            ).first()
            if exists:
                raise AppError("用户名已存在", status_code=409)
            conn.execute(
                text(
                    "INSERT INTO app_users "
                    "(username, password_hash, user_role, is_active, created_at) "
                    "VALUES (:u, :p, :r, 1, :ts)"
                ),
                {"u": username, "p": hash_password(password), "r": role, "ts": now},
            )
            row = conn.execute(
                text(
                    "SELECT id, username, user_role FROM app_users WHERE username = :u"
                ),
                {"u": username},
            ).first()
        return AuthUser(id=int(row[0]), username=str(row[1]), role=str(row[2]))

    def upsert_user(self, username: str, password: str, role: str = "viewer") -> AuthUser:
        """CLI 用：存在则更新密码/角色，不存在则创建。"""
        username = (username or "").strip()
        if not USERNAME_RE.match(username):
            raise AppError("用户名需为 3-32 位字母、数字、下划线、点或短横线", status_code=400)
        if len(password or "") < 8:
            raise AppError("密码至少 8 位", status_code=400)
        if role not in ROLES:
            raise AppError(f"角色必须是: {', '.join(sorted(ROLES))}", status_code=400)
        now = time.time()
        with self.engine.begin() as conn:
            row = conn.execute(
                text("SELECT id FROM app_users WHERE username = :u"), {"u": username}
            ).first()
            if row:
                conn.execute(
                    text(
                        "UPDATE app_users SET password_hash = :p, user_role = :r, "
                        "is_active = 1 WHERE username = :u"
                    ),
                    {"p": hash_password(password), "r": role, "u": username},
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO app_users "
                        "(username, password_hash, user_role, is_active, created_at) "
                        "VALUES (:u, :p, :r, 1, :ts)"
                    ),
                    {"u": username, "p": hash_password(password), "r": role, "ts": now},
                )
            row = conn.execute(
                text(
                    "SELECT id, username, user_role FROM app_users WHERE username = :u"
                ),
                {"u": username},
            ).first()
        return AuthUser(id=int(row[0]), username=str(row[1]), role=str(row[2]))

    def authenticate(self, username: str, password: str) -> AuthUser | None:
        username = (username or "").strip()
        self._check_login_throttle(username)
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT id, username, password_hash, user_role, is_active "
                    "FROM app_users WHERE username = :u"
                ),
                {"u": username},
            ).mappings().first()
        if not row or not bool(row["is_active"]) or not verify_password(
            password or "", str(row["password_hash"])
        ):
            self._record_failure(username)
            return None
        self._clear_failures(username)
        return AuthUser(
            id=int(row["id"]), username=str(row["username"]), role=str(row["user_role"])
        )

    def set_password(self, username: str, password: str) -> None:
        if len(password or "") < 8:
            raise AppError("密码至少 8 位", status_code=400)
        with self.engine.begin() as conn:
            result = conn.execute(
                text("UPDATE app_users SET password_hash = :p WHERE username = :u"),
                {"p": hash_password(password), "u": username},
            )
            if result.rowcount == 0:
                raise AppError("用户不存在", status_code=404)

    def set_active(self, username: str, active: bool) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text("UPDATE app_users SET is_active = :a WHERE username = :u"),
                {"a": 1 if active else 0, "u": username},
            )

    def list_users(self) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, username, user_role, is_active, created_at "
                    "FROM app_users ORDER BY id"
                )
            ).mappings().all()
        return [
            {
                "id": r["id"],
                "username": r["username"],
                "role": r["user_role"],
                "active": bool(r["is_active"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------ tokens
    def issue_token(self, user: AuthUser, ttl_hours: int | None = None) -> tuple[str, float]:
        ttl = ttl_hours or self.settings.auth_token_ttl_hours
        token = secrets.token_urlsafe(32)
        now = time.time()
        expires_at = now + max(1, ttl) * 3600
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO auth_tokens "
                    "(token_hash, user_id, created_at, expires_at, revoked) "
                    "VALUES (:h, :uid, :ts, :exp, 0)"
                ),
                {
                    "h": _token_hash(token),
                    "uid": user.id,
                    "ts": now,
                    "exp": expires_at,
                },
            )
        return token, expires_at

    def resolve_token(self, token: str) -> AuthUser | None:
        if not token:
            return None
        now = time.time()
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT u.id, u.username, u.user_role "
                    "FROM auth_tokens t JOIN app_users u ON u.id = t.user_id "
                    "WHERE t.token_hash = :h AND t.revoked = 0 "
                    "AND t.expires_at > :now AND u.is_active = 1"
                ),
                {"h": _token_hash(token), "now": now},
            ).mappings().first()
        if not row:
            return None
        return AuthUser(
            id=int(row["id"]), username=str(row["username"]), role=str(row["user_role"])
        )

    def cleanup_tokens(self, older_than_days: int = 1) -> int:
        """清理过期/已吊销的 Token，避免 auth_tokens 无限增长。"""
        cutoff = time.time() - max(1, older_than_days) * 86400
        with self.engine.begin() as conn:
            result = conn.execute(
                text(
                    "DELETE FROM auth_tokens WHERE expires_at < :cutoff "
                    "OR (revoked = 1 AND created_at < :cutoff)"
                ),
                {"cutoff": cutoff},
            )
            deleted = int(result.rowcount or 0)
        if deleted:
            logger.info("cleaned up %d expired/revoked auth tokens", deleted)
        return deleted

    def revoke_token(self, token: str) -> None:
        if not token:
            return
        with self.engine.begin() as conn:
            conn.execute(
                text("UPDATE auth_tokens SET revoked = 1 WHERE token_hash = :h"),
                {"h": _token_hash(token)},
            )

    # ------------------------------------------------------------ throttle
    def _check_login_throttle(self, username: str) -> None:
        if not username:
            return
        now = time.time()
        with self._failure_lock:
            count, last = self._failures.get(username, (0, 0.0))
            if count >= _LOGIN_MAX_FAILURES and now - last < _LOGIN_WINDOW:
                retry = max(1, int(_LOGIN_WINDOW - (now - last)) + 1)
                raise RateLimitError("登录失败次数过多，请稍后再试", retry_after=retry)

    def _record_failure(self, username: str) -> None:
        now = time.time()
        with self._failure_lock:
            count, last = self._failures.get(username, (0, 0.0))
            if now - last > _LOGIN_WINDOW:
                count = 0
            self._failures[username] = (count + 1, now)

    def _clear_failures(self, username: str) -> None:
        with self._failure_lock:
            self._failures.pop(username, None)
