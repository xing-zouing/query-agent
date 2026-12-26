from __future__ import annotations

from sqlalchemy import Double

from app.db.app_models import (
    app_users,
    auth_tokens,
    query_cache,
    query_events,
    table_versions,
    write_proposals,
)


def test_epoch_timestamp_columns_use_double_precision() -> None:
    """MySQL FLOAT 存 epoch 只有约 7 位有效数字，会导致提案/Token 提前过期。"""
    checks = {
        query_cache: ("created_at", "last_hit_at"),
        query_events: ("ts",),
        app_users: ("created_at",),
        auth_tokens: ("created_at", "expires_at"),
        write_proposals: ("created_at", "expires_at", "executed_at"),
        table_versions: ("updated_at",),
    }
    for table, columns in checks.items():
        for column in columns:
            assert isinstance(table.c[column].type, Double), f"{table.name}.{column}"
