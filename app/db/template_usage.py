"""模板使用次数统计，用于按表取最常用的前 N 个模板。"""
from __future__ import annotations

import time

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.logging import get_logger

logger = get_logger(__name__)


class TemplateUsageStore:
    def __init__(self, app_engine: Engine):
        self.engine = app_engine

    def record(self, template_name: str) -> None:
        now = time.time()
        with self.engine.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT usage_count FROM template_usage WHERE template_name = :name"
                ),
                {"name": template_name},
            ).first()
            if row:
                conn.execute(
                    text(
                        "UPDATE template_usage SET usage_count = usage_count + 1, "
                        "last_used_at = :ts WHERE template_name = :name"
                    ),
                    {"name": template_name, "ts": now},
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO template_usage (template_name, usage_count, last_used_at) "
                        "VALUES (:name, 1, :ts)"
                    ),
                    {"name": template_name, "ts": now},
                )

    def counts(self) -> dict[str, int]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT template_name, usage_count FROM template_usage")
            ).all()
        return {str(row[0]): int(row[1]) for row in rows}
