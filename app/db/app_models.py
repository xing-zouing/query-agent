"""应用自身状态库（缓存索引、指标、会话、检索统计、向量兜底表）。

业务库与状态库分离：业务库可切换为 MySQL，状态库默认仍用本地 SQLite，
便于端侧缓存和指标独立于云端数据源。
"""
from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    Double,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
)
from sqlalchemy.dialects.mysql import LONGTEXT

app_metadata = MetaData()

query_cache = Table(
    "query_cache",
    app_metadata,
    Column("id", String(64), primary_key=True),
    Column("category", String(32), nullable=False, index=True),
    Column("question", Text, nullable=False),
    Column("normalized_question", Text, nullable=False),
    Column("sql", Text, nullable=False),
    # 缓存结果可能较大；MySQL 下使用 LONGTEXT，避免超过 TEXT 64KB
    Column("result_json", Text().with_variant(LONGTEXT, "mysql"), nullable=False),
    Column("columns_json", Text, nullable=False),
    Column("row_count", Integer, nullable=False, default=0),
    Column("created_at", Double, nullable=False),
    Column("ttl_seconds", Integer, nullable=False),
    Column("data_version", String(32), nullable=False),
    Column("hit_count", Integer, nullable=False, default=0),
    Column("tokens_saved", Integer, nullable=False, default=0),
    Column("cost_tokens", Integer, nullable=False, default=0),
    Column("last_hit_at", Double, nullable=True),
    Column("source", String(32), nullable=False, default="chat"),
)

cache_meta = Table(
    "cache_meta",
    app_metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=False),
    Column("updated_at", Double, nullable=False),
)

query_events = Table(
    "query_events",
    app_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("request_id", String(64), nullable=False, index=True),
    Column("ts", Double, nullable=False, index=True),
    Column("user_id", String(64), nullable=False, index=True),
    Column("session_id", String(64), nullable=True),
    Column("intent", String(32), nullable=False),
    Column("category", String(32), nullable=True),
    Column("cache_hit", Boolean, nullable=False, default=False),
    Column("sql", Text, nullable=True),
    Column("duration_ms", Integer, nullable=False, default=0),
    Column("prompt_tokens", Integer, nullable=False, default=0),
    Column("completion_tokens", Integer, nullable=False, default=0),
    Column("total_tokens", Integer, nullable=False, default=0),
    Column("saved_tokens", Integer, nullable=False, default=0),
    Column("error", Text, nullable=True),
)

kb_retrieval_stats = Table(
    "kb_retrieval_stats",
    app_metadata,
    Column("chunk_id", String(64), primary_key=True),
    Column("source", Text, nullable=False),
    Column("title", Text, nullable=False, default=""),
    Column("retrieval_count", Integer, nullable=False, default=0),
    Column("last_retrieved_at", Double, nullable=False, default=0.0),
)

chat_messages = Table(
    "chat_messages",
    app_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("session_id", String(64), nullable=False, index=True),
    Column("user_id", String(64), nullable=False),
    Column("role", String(16), nullable=False),
    Column("content", Text, nullable=False),
    Column("created_at", Double, nullable=False),
)

# ---------------- 认证 / 写操作 / 版本 ----------------
app_users = Table(
    "app_users",
    app_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("username", String(64), nullable=False, unique=True),
    Column("password_hash", String(256), nullable=False),
    Column("user_role", String(16), nullable=False, default="viewer"),
    Column("is_active", Boolean, nullable=False, default=True),
    Column("created_at", Double, nullable=False),
)

auth_tokens = Table(
    "auth_tokens",
    app_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("user_id", Integer, nullable=False),
    Column("created_at", Double, nullable=False),
    Column("expires_at", Double, nullable=False),
    Column("revoked", Boolean, nullable=False, default=False),
)

write_proposals = Table(
    "write_proposals",
    app_metadata,
    Column("id", String(40), primary_key=True),
    Column("user_id", String(64), nullable=False),
    Column("action_name", String(64), nullable=False),
    Column("params_json", Text, nullable=False),
    Column("target_json", Text, nullable=False, default="{}"),
    Column("base_versions_json", Text, nullable=False, default="{}"),
    Column("preview_sql", Text, nullable=False),
    Column("status", String(16), nullable=False, default="pending"),
    Column("created_at", Double, nullable=False),
    Column("expires_at", Double, nullable=False),
    Column("executed_at", Double, nullable=True),
    Column("result_json", Text().with_variant(LONGTEXT, "mysql"), nullable=True),
)

write_audit = Table(
    "write_audit",
    app_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", Double, nullable=False),
    Column("request_id", String(64), nullable=False, default="-"),
    Column("user_id", String(64), nullable=False),
    Column("action_name", String(64), nullable=False),
    Column("params_json", Text, nullable=False),
    Column("sql_preview", Text, nullable=False),
    Column("affected_rows", Integer, nullable=False, default=0),
    Column("before_json", Text, nullable=False, default="{}"),
    Column("after_json", Text, nullable=False, default="{}"),
    Column("table_versions_json", Text, nullable=False, default="{}"),
    Column("status", String(16), nullable=False),
    Column("error_text", Text, nullable=True),
)

table_versions = Table(
    "table_versions",
    app_metadata,
    Column("table_name", String(64), primary_key=True),
    Column("version_no", Integer, nullable=False, default=1),
    Column("updated_at", Double, nullable=False),
)

template_usage = Table(
    "template_usage",
    app_metadata,
    Column("template_name", String(64), primary_key=True),
    Column("usage_count", Integer, nullable=False, default=0),
    Column("last_used_at", Double, nullable=False, default=0.0),
)

Index("ix_auth_tokens_user", auth_tokens.c.user_id)
Index("ix_write_proposals_user_status", write_proposals.c.user_id, write_proposals.c.status)
Index("ix_write_audit_ts", write_audit.c.ts)
Index("ix_write_audit_user", write_audit.c.user_id)

# SQLite 向量兜底存储（chromadb 不可用时自动启用）
vectors = Table(
    "vectors",
    app_metadata,
    Column("collection", String(64), nullable=False, primary_key=True),
    Column("id", String(128), nullable=False, primary_key=True),
    Column("document", Text, nullable=False, default=""),
    Column("metadata_json", Text, nullable=False, default="{}"),
    Column("embedding", Text, nullable=False),  # JSON list[float] / base64
    Column("created_at", Double, nullable=False),
)

Index("ix_vectors_collection", vectors.c.collection)
# MySQL 不能直接给 TEXT 建无长度索引；使用 191 字符前缀（SQLite 会忽略该方言参数）
Index("ix_query_cache_norm", query_cache.c.normalized_question, mysql_length=191)
Index("ix_query_events_intent_ts", query_events.c.intent, query_events.c.ts)
Index("ix_chat_messages_session_created", chat_messages.c.session_id, chat_messages.c.created_at)
