"""表级数据版本管理。

写操作只递增受影响表的版本；缓存条目记录自己依赖的表版本，
因此只有相关表的缓存会失效，其他表的历史结果仍可复用。
"""
from __future__ import annotations

import re
import time

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.logging import get_logger

logger = get_logger(__name__)

_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class VersionManager:
    def __init__(self, app_engine: Engine):
        self.engine = app_engine

    @staticmethod
    def _clean(tables: list[str] | tuple[str, ...]) -> list[str]:
        return sorted({t for t in tables if t and _TABLE_RE.match(t)})

    def ensure_tables(self, tables: list[str] | tuple[str, ...]) -> None:
        names = self._clean(tables)
        if not names:
            return
        now = time.time()
        with self.engine.begin() as conn:
            for name in names:
                exists = conn.execute(
                    text(
                        "SELECT 1 FROM table_versions WHERE table_name = :name"
                    ),
                    {"name": name},
                ).first()
                if not exists:
                    conn.execute(
                        text(
                            "INSERT INTO table_versions (table_name, version_no, updated_at) "
                            "VALUES (:name, 1, :ts)"
                        ),
                        {"name": name, "ts": now},
                    )

    def snapshot(self, tables: list[str] | tuple[str, ...]) -> dict[str, int]:
        names = self._clean(tables)
        if not names:
            return {}
        versions: dict[str, int] = {}
        with self.engine.connect() as conn:
            for name in names:
                row = conn.execute(
                    text(
                        "SELECT version_no FROM table_versions WHERE table_name = :name"
                    ),
                    {"name": name},
                ).first()
                versions[name] = int(row[0]) if row else 1
        return versions

    def bump(self, tables: list[str] | tuple[str, ...], reason: str = "write") -> dict[str, int]:
        names = self._clean(tables)
        if not names:
            return {}
        now = time.time()
        result: dict[str, int] = {}
        with self.engine.begin() as conn:
            for name in names:
                row = conn.execute(
                    text(
                        "SELECT version_no FROM table_versions WHERE table_name = :name"
                    ),
                    {"name": name},
                ).first()
                if row:
                    new_version = int(row[0]) + 1
                    conn.execute(
                        text(
                            "UPDATE table_versions SET version_no = :v, updated_at = :ts "
                            "WHERE table_name = :name"
                        ),
                        {"v": new_version, "ts": now, "name": name},
                    )
                else:
                    new_version = 2
                    conn.execute(
                        text(
                            "INSERT INTO table_versions (table_name, version_no, updated_at) "
                            "VALUES (:name, :v, :ts)"
                        ),
                        {"name": name, "v": new_version, "ts": now},
                    )
                result[name] = new_version
        logger.info("table versions bumped (%s): %s", reason, result)
        return result

    def all_versions(self) -> dict[str, int]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT table_name, version_no FROM table_versions")
            ).all()
        return {str(row[0]): int(row[1]) for row in rows}
