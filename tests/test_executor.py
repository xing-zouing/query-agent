from __future__ import annotations

import asyncio

import pytest

from app.core.exceptions import QueryTimeoutError


SLOW_SQL = (
    "WITH RECURSIVE cnt(x) AS ("
    "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 2000000"
    ") SELECT COUNT(*) FROM cnt"
)


def test_timeout_handler_is_cleared(context) -> None:
    # 先跑一个会触发 SQLite progress handler 的查询
    result, _ = asyncio.run(context.executor.execute("SELECT COUNT(*) FROM orders"))
    assert result.rows[0][0] >= 900

    # 再跑一个消耗大量 VM 指令的查询，确认没有残留的中断 handler
    result, _ = asyncio.run(
        context.executor.execute(
            "WITH RECURSIVE cnt(x) AS ("
            "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 20000"
            ") SELECT COUNT(*) FROM cnt",
            timeout=10,
        )
    )
    assert result.rows[0][0] == 20000

    # 后续普通查询不受影响
    result, _ = asyncio.run(context.executor.execute("SELECT COUNT(*) FROM customers"))
    assert result.rows[0][0] == 60


def test_timeout_is_enforced(context) -> None:
    with pytest.raises(QueryTimeoutError):
        asyncio.run(context.executor.execute(SLOW_SQL, timeout=0.01))
    # 超时后连接与连接池仍可继续使用
    result, _ = asyncio.run(context.executor.execute("SELECT COUNT(*) FROM regions"))
    assert result.rows[0][0] == 6


def test_read_during_write_is_not_eligible_for_cache(context) -> None:
    async def run_query():
        async with context.rw_lock.write():
            result, _ = await context.executor.execute("SELECT COUNT(*) FROM orders")
            return result

    result = asyncio.run(run_query())
    assert result.rows
    assert not result.cache_snapshot_valid
