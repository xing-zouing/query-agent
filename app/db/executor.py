"""SQL 安全校验与只读执行。

安全策略：
- 只允许单条 SELECT / WITH ... SELECT
- 屏蔽 DDL/DML、文件读写、系统库探测、危险函数、锁语句
- 自动补 LIMIT，并在驱动层强制截断行数
- SQLite 用 progress handler 中断超时查询；MySQL 用 MAX_EXECUTION_TIME
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import re
import sqlite3
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings, get_settings
from app.core.exceptions import (
    QueryExecutionError,
    QueryTimeoutError,
    SQLValidationError,
)
from app.core.logging import get_logger

logger = get_logger(__name__)

MAX_SQL_LENGTH = 20_000

_STRING_QUOTES = {"'", '"', "`"}

_FORBIDDEN_KEYWORDS = {
    "insert", "update", "delete", "drop", "alter", "create", "truncate",
    "grant", "revoke", "attach", "detach", "pragma", "vacuum", "call",
    "execute", "merge", "rename", "lock", "unlock", "commit", "rollback",
    "savepoint", "set",
}

_DANGEROUS_PATTERNS = [
    (re.compile(r"\binto\b", re.I), "禁止 SELECT ... INTO / 写入文件"),
    (re.compile(r"\breplace\s+into\b", re.I), "禁止 REPLACE INTO"),
    (re.compile(r"\bload\s+data\b", re.I), "禁止 LOAD DATA"),
    (re.compile(r"\bfor\s+update\b", re.I), "禁止加锁读"),
    (re.compile(
        r"\b(sleep|benchmark|pg_sleep|sys_eval|load_file|load_extension|"
        r"readfile|writefile|xp_cmdshell)\s*\(",
        re.I,
    ), "禁止危险函数"),
    (re.compile(r"\b(sqlite_master|sqlite_schema|sqlite_temp_master)\b", re.I),
     "禁止探测系统表"),
    (re.compile(r"\bpragma_\w+", re.I), "禁止探测 SQLite 系统 pragma"),
    (re.compile(r"\b(information_schema|performance_schema|mysql|sys)\.", re.I),
     "禁止探测系统库"),
]

@dataclass
class SafeSQL:
    sql: str
    original: str
    was_limited: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class ExecutionResult:
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    duration_ms: int
    sql: str
    tables: list[str] = field(default_factory=list)
    table_versions: dict[str, int] = field(default_factory=dict)
    cache_snapshot_valid: bool = True

    def preview(self, limit: int = 20) -> dict[str, Any]:
        return {
            "columns": self.columns,
            "rows": self.rows[:limit],
            "row_count": self.row_count,
            "truncated": self.truncated,
        }


@dataclass
class PlanAnalysis:
    dialect: str
    plan: Any
    summary: str
    full_scan_tables: list[str] = field(default_factory=list)


def _strip_comments(sql: str) -> str:
    """去掉 -- 与 /* */ 注释，保留字符串字面量内容。"""
    out: list[str] = []
    i, n = 0, len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:  # 转义的引号
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = None
            elif ch == "\\" and i + 1 < n:
                out.append(sql[i + 1])
                i += 2
                continue
            i += 1
            continue
        if ch in _STRING_QUOTES:
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] not in "\r\n":
                i += 1
            out.append(" ")
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _mask_literals(sql: str) -> str:
    """把字符串/引号标识符内部替换为空格，长度保持不变，便于正则定位。"""
    chars = list(sql)
    i, n = 0, len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote:
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    chars[i] = chars[i + 1] = " "
                    i += 2
                    continue
                quote = None
            elif ch == "\\" and i + 1 < n:
                chars[i] = chars[i + 1] = " "
                i += 2
                continue
            else:
                chars[i] = " "
        elif ch in _STRING_QUOTES:
            quote = ch
        i += 1
    return "".join(chars)


class SQLGuard:
    def __init__(self, max_rows: int = 500):
        self.max_rows = max(1, min(5000, max_rows))

    def validate(self, sql: str) -> SafeSQL:
        if not sql or not sql.strip():
            raise SQLValidationError("SQL 不能为空")
        if len(sql) > MAX_SQL_LENGTH:
            raise SQLValidationError(f"SQL 过长（>{MAX_SQL_LENGTH} 字符）")

        cleaned = _strip_comments(sql).strip().rstrip(";").strip()
        masked = _mask_literals(cleaned)

        statements = [s for s in re.split(r";", masked) if s.strip()]
        if len(statements) > 1:
            raise SQLValidationError("仅允许执行单条 SQL 语句")

        head = masked.lstrip().lower()
        if not (head.startswith("select") or head.startswith("with")):
            raise SQLValidationError("仅允许只读查询（SELECT / WITH）")

        code = masked.lower()
        for keyword in _FORBIDDEN_KEYWORDS:
            if re.search(rf"\b{keyword}\b", code):
                raise SQLValidationError(f"SQL 包含禁止的关键字: {keyword.upper()}")
        for pattern, message in _DANGEROUS_PATTERNS:
            if pattern.search(code):
                raise SQLValidationError(message)

        # CTE 必须以 SELECT 结尾（防止 WITH ... VALUES 之外的怪写法）
        if head.startswith("with") and not re.search(r"\bselect\b", code):
            raise SQLValidationError("WITH 查询缺少 SELECT")

        limited_sql, was_limited = self._enforce_limit(cleaned, masked)
        return SafeSQL(sql=limited_sql, original=sql, was_limited=was_limited)

    def _enforce_limit(self, sql: str, masked: str) -> tuple[str, bool]:
        matches = list(re.finditer(r"\blimit\b", masked, re.I))
        if not matches:
            return f"{sql}\nLIMIT {self.max_rows}", True

        last = matches[-1]
        tail = masked[last.end():]
        comma = re.match(r"\s*(\d+)\s*,\s*(\d+)", tail)
        offset = re.match(r"\s*(\d+)(?:\s+offset\s+\d+)?", tail, re.I)

        if comma:
            start = last.end() + comma.start(2)
            end = last.end() + comma.end(2)
            count = int(comma.group(2))
        elif offset:
            start = last.end() + offset.start(1)
            end = last.end() + offset.end(1)
            count = int(offset.group(1))
        else:
            raise SQLValidationError("LIMIT 必须使用整数字面量")

        if count <= self.max_rows:
            return sql, False
        patched = sql[:start] + str(self.max_rows) + sql[end:]
        return patched, True


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat(sep=" ") if isinstance(value, dt.datetime) else value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return base64.b64encode(raw).decode("ascii")
    return str(value)


class SQLExecutor:
    def __init__(
        self,
        engine: Engine,
        settings: Settings | None = None,
        *,
        rw_lock=None,
        version_manager=None,
    ):
        self.engine = engine
        self.settings = settings or get_settings()
        self.guard = SQLGuard(self.settings.sql_max_rows)
        self.dialect = engine.dialect.name
        self.rw_lock = rw_lock
        self.version_manager = version_manager

    def _raw_exec_options(self) -> dict[str, bool] | None:
        # MySQL/PyMySQL 会把 SQL 中的 % 当成参数占位符（如 DATE_FORMAT('%Y-%m')）；
        # no_parameters=True 让驱动跳过占位符格式化。
        return {"no_parameters": True} if self.dialect == "mysql" else None

    # ------------------------------------------------------------ execute
    async def execute(self, sql: str, *, max_rows: int | None = None,
                      timeout: float | None = None) -> tuple[ExecutionResult, SafeSQL]:
        safe = self.guard.validate(sql)
        max_rows = min(max_rows or self.settings.sql_max_rows, self.settings.sql_max_rows)
        timeout = timeout or float(self.settings.sql_timeout_seconds)

        from app.db.schema import extract_table_names

        tables = sorted(extract_table_names(safe.sql))
        # 保留 MVCC/WAL 的非阻塞读。写操作先递增版本再提交业务数据；
        # 写锁持有期间读到的结果不能写入该新版本下的缓存。
        cache_snapshot_valid = not (self.rw_lock and self.rw_lock.writer_active)
        versions: dict[str, int] = {}
        if self.version_manager is not None:
            try:
                versions = self.version_manager.snapshot(tables)
            except Exception as exc:
                cache_snapshot_valid = False
                logger.warning("读取表版本失败: %s", exc)
        try:
            result = await asyncio.wait_for(
                run_in_threadpool(self._execute_sync, safe.sql, max_rows, timeout),
                timeout=timeout + 2.0,
            )
        except asyncio.TimeoutError as exc:
            raise QueryTimeoutError(f"查询超时（>{timeout:.0f}s）") from exc
        result.tables = tables
        result.table_versions = versions
        result.cache_snapshot_valid = cache_snapshot_valid
        return result, safe

    def _execute_sync(self, sql: str, max_rows: int, timeout: float) -> ExecutionResult:
        started = time.perf_counter()
        try:
            with self.engine.connect() as conn:
                if self.dialect == "mysql":
                    try:
                        conn.exec_driver_sql(
                            f"SET SESSION MAX_EXECUTION_TIME={int(timeout * 1000)}"
                        )
                    except Exception:
                        pass
                    try:
                        conn.exec_driver_sql("SET SESSION TRANSACTION READ ONLY")
                    except Exception:
                        pass
                elif self.dialect == "sqlite":
                    try:
                        conn.exec_driver_sql("PRAGMA query_only=ON")
                    except Exception:
                        pass
                    self._install_sqlite_timeout(conn, timeout)
                try:
                    result = conn.exec_driver_sql(
                        sql, execution_options=self._raw_exec_options()
                    )
                    columns = list(result.keys())
                    rows = result.fetchmany(max_rows + 1)
                    truncated = len(rows) > max_rows
                    rows = rows[:max_rows]
                    payload = [[_json_safe(v) for v in row] for row in rows]
                finally:
                    # 必须清除 progress handler，否则连接归还连接池后会误伤后续查询
                    if self.dialect == "sqlite":
                        self._clear_sqlite_timeout(conn)
                    conn.rollback()
        except SQLAlchemyError as exc:
            message = self._friendly_error(exc)
            if "interrupted" in message.lower() or "timeout" in message.lower():
                raise QueryTimeoutError(f"查询超时或被中断: {message}") from exc
            raise QueryExecutionError(message) from exc
        except Exception as exc:  # pragma: no cover
            raise QueryExecutionError(f"查询执行失败: {exc}") from exc

        duration = int((time.perf_counter() - started) * 1000)
        return ExecutionResult(
            columns=columns,
            rows=payload,
            row_count=len(payload),
            truncated=truncated,
            duration_ms=duration,
            sql=sql,
        )

    def _install_sqlite_timeout(self, conn, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        try:
            raw = conn.connection.dbapi_connection
            if isinstance(raw, sqlite3.Connection):
                raw.set_progress_handler(
                    lambda: 1 if time.monotonic() > deadline else 0, 10_000
                )
        except Exception:  # pragma: no cover
            pass

    def _clear_sqlite_timeout(self, conn) -> None:
        try:
            raw = conn.connection.dbapi_connection
            if isinstance(raw, sqlite3.Connection):
                raw.set_progress_handler(None, 0)
        except Exception:  # pragma: no cover
            pass

    def _friendly_error(self, exc: SQLAlchemyError) -> str:
        orig = getattr(exc, "orig", None)
        text = str(orig or exc)
        return text[:500]

    # ------------------------------------------------------------ explain
    def explain(self, sql: str) -> PlanAnalysis:
        safe = self.guard.validate(sql)
        started = time.perf_counter()
        with self.engine.connect() as conn:
            if self.dialect == "sqlite":
                result = conn.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN {safe.sql}",
                    execution_options=self._raw_exec_options(),
                )
                rows = [tuple(r) for r in result.fetchall()]
                plan = rows
                summary_lines = [" | ".join(str(v) for v in row) for row in rows]
                summary = "\n".join(summary_lines)
                full_scans = []
                for line in summary_lines:
                    m = re.search(r"\bSCAN\s+(?:TABLE\s+)?([\w`\"]+)", line, re.I)
                    if m and "USING" not in line.upper():
                        full_scans.append(m.group(1).strip("`\""))
            elif self.dialect == "mysql":
                options = self._raw_exec_options()
                try:
                    result = conn.exec_driver_sql(
                        f"EXPLAIN FORMAT=JSON {safe.sql}",
                        execution_options=options,
                    )
                    raw = result.scalar()
                    import json

                    plan = json.loads(raw) if isinstance(raw, str) else raw
                    summary = json.dumps(plan, ensure_ascii=False)[:4000]
                    full_scans = self._mysql_full_scans(plan)
                except Exception:
                    result = conn.exec_driver_sql(
                        f"EXPLAIN {safe.sql}", execution_options=options
                    )
                    rows = [dict(r._mapping) for r in result.fetchall()]
                    plan = rows
                    summary = "\n".join(str(r) for r in rows)[:4000]
                    full_scans = [
                        str(r.get("table")) for r in rows if str(r.get("type", "")).upper() == "ALL"
                    ]
            else:  # pragma: no cover - 其它方言
                result = conn.exec_driver_sql(
                    f"EXPLAIN {safe.sql}",
                    execution_options=self._raw_exec_options(),
                )
                rows = [tuple(r) for r in result.fetchall()]
                plan = rows
                summary = "\n".join(str(r) for r in rows)[:4000]
                full_scans = []
            conn.rollback()
        logger.debug("explain took %.1fms", (time.perf_counter() - started) * 1000)
        return PlanAnalysis(
            dialect=self.dialect,
            plan=plan,
            summary=summary,
            full_scan_tables=sorted(set(filter(None, full_scans))),
        )

    @staticmethod
    def _mysql_full_scans(plan: Any) -> list[str]:
        found: list[str] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if str(node.get("access_type", "")).upper() == "ALL" and node.get("table_name"):
                    found.append(str(node["table_name"]))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(plan)
        return found
