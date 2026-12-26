"""数据库引擎管理：业务库（可切 MySQL）+ 应用状态库（SQLite）。"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import QueuePool, StaticPool

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.app_models import app_metadata

logger = get_logger(__name__)

_business_engine: Engine | None = None
_write_engine: Engine | None = None
_app_engine: Engine | None = None
_engine_urls: tuple[str, str] | None = None


def _build_engine(url: str, *, readonly_hint: bool = False) -> Engine:
    is_sqlite = url.startswith("sqlite")
    kwargs: dict[str, Any] = {"pool_pre_ping": True, "future": True, "echo": False}
    if is_sqlite:
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        if ":memory:" in url:
            kwargs["poolclass"] = StaticPool
        else:
            kwargs["poolclass"] = QueuePool
            kwargs["pool_size"] = 5
            kwargs["max_overflow"] = 10
    else:
        settings = get_settings()
        kwargs["poolclass"] = QueuePool
        kwargs["pool_size"] = settings.db_pool_size
        kwargs["max_overflow"] = settings.db_max_overflow
        kwargs["pool_recycle"] = 1800

    engine = create_engine(url, **kwargs)

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_on_connect(dbapi_conn, _record):  # pragma: no cover - driver level
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

    if readonly_hint:
        logger.debug("business engine ready: %s", _mask_url(url))
    return engine


def _mask_url(url: str) -> str:
    if "@" in url and "://" in url:
        prefix, rest = url.split("://", 1)
        return f"{prefix}://***@{rest.split('@', 1)[1]}"
    return url


def get_business_engine(settings: Settings | None = None) -> Engine:
    global _business_engine, _app_engine, _engine_urls
    settings = settings or get_settings()
    urls = (settings.business_db_url, settings.app_db_url)
    if _business_engine is None or _engine_urls != urls:
        dispose_engines()
        _engine_urls = urls
        _business_engine = _build_engine(settings.business_db_url, readonly_hint=True)
        _app_engine = _build_engine(settings.app_db_url)
    assert _app_engine is not None
    return _business_engine


def get_write_engine(settings: Settings | None = None) -> Engine:
    """独立的写连接池。

    读执行器会在连接上设置 SQLite query_only / MySQL 只读事务，
    因此写操作不能复用读连接池，否则会拿到只读会话。
    """
    global _write_engine
    settings = settings or get_settings()
    get_business_engine(settings)  # 确保 URL 变化时同步重建
    if _write_engine is None:
        _write_engine = _build_engine(settings.business_db_url)
    return _write_engine


def get_app_engine(settings: Settings | None = None) -> Engine:
    if _app_engine is None:
        get_business_engine(settings)
    assert _app_engine is not None
    return _app_engine


def _ensure_app_columns(engine: Engine) -> None:
    """轻量迁移：create_all 不会给已存在的表补列。"""
    inspector = inspect(engine)
    if not inspector.has_table("write_proposals"):
        return
    columns = {c["name"] for c in inspector.get_columns("write_proposals")}
    with engine.begin() as conn:
        if "target_json" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE write_proposals ADD COLUMN target_json TEXT NULL"
            )
        if "base_versions_json" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE write_proposals ADD COLUMN base_versions_json TEXT NULL"
            )


_TIMESTAMP_COLUMNS: dict[str, tuple[str, ...]] = {
    "query_cache": ("created_at", "last_hit_at"),
    "cache_meta": ("updated_at",),
    "query_events": ("ts",),
    "kb_retrieval_stats": ("last_retrieved_at",),
    "chat_messages": ("created_at",),
    "app_users": ("created_at",),
    "auth_tokens": ("created_at", "expires_at"),
    "write_proposals": ("created_at", "expires_at", "executed_at"),
    "write_audit": ("ts",),
    "table_versions": ("updated_at",),
    "template_usage": ("last_used_at",),
    "vectors": ("created_at",),
}


def _migrate_timestamp_columns(engine: Engine) -> None:
    """MySQL 的 FLOAT 只有约 7 位有效数字，epoch 时间戳会丢失几十秒。

    这会导致写提案刚创建就被判断为“已过期”。统一升级为 DOUBLE；
    SQLite 的 REAL 本身就是双精度，无需迁移。
    """
    if engine.dialect.name != "mysql":
        return
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, columns in _TIMESTAMP_COLUMNS.items():
            if not inspector.has_table(table):
                continue
            existing = {c["name"]: c for c in inspector.get_columns(table)}
            for column in columns:
                info = existing.get(column)
                if not info:
                    continue
                type_name = str(info.get("type", "")).lower()
                if not type_name.startswith("float"):
                    continue
                nullable = "NULL" if info.get("nullable", True) else "NOT NULL"
                conn.exec_driver_sql(
                    f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` "
                    f"DOUBLE {nullable}"
                )
                logger.info("migrated timestamp column %s.%s FLOAT -> DOUBLE", table, column)


def init_app_db(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    engine = get_app_engine(settings)
    app_metadata.create_all(engine)
    _ensure_app_columns(engine)
    _migrate_timestamp_columns(engine)
    now = time.time()
    with engine.begin() as conn:
        exists = conn.execute(
            text("SELECT value FROM cache_meta WHERE `key` = 'data_version'")
        ).first()
        if not exists:
            conn.execute(
                text(
                    "INSERT INTO cache_meta (`key`, value, updated_at) "
                    "VALUES ('data_version', '1', :ts)"
                ),
                {"ts": now},
            )
    logger.info("app db ready (%s tables)", len(app_metadata.tables))


def dispose_engines() -> None:
    global _business_engine, _write_engine, _app_engine, _engine_urls
    if _business_engine is not None:
        _business_engine.dispose()
    if _write_engine is not None:
        _write_engine.dispose()
    if _app_engine is not None:
        _app_engine.dispose()
    _business_engine = None
    _write_engine = None
    _app_engine = None
    _engine_urls = None


def ping(engine: Engine) -> tuple[bool, str]:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:  # pragma: no cover - depends on deployment
        return False, str(exc)
