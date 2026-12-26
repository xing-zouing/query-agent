from __future__ import annotations

import pytest

from app.core.exceptions import SQLValidationError
from app.db.executor import SQLGuard


@pytest.fixture()
def guard() -> SQLGuard:
    return SQLGuard(max_rows=100)


def test_select_allowed_and_limit_added(guard: SQLGuard) -> None:
    safe = guard.validate("SELECT * FROM orders")
    assert safe.was_limited
    assert safe.sql.endswith("LIMIT 100")


def test_existing_limit_preserved(guard: SQLGuard) -> None:
    safe = guard.validate("SELECT * FROM orders LIMIT 10")
    assert not safe.was_limited
    assert "LIMIT 10" in safe.sql


def test_oversized_limit_rewritten(guard: SQLGuard) -> None:
    safe = guard.validate("SELECT * FROM orders LIMIT 5000")
    assert safe.was_limited
    assert "LIMIT 100" in safe.sql

    safe = guard.validate("SELECT * FROM orders LIMIT 20, 5000")
    assert safe.was_limited
    assert "LIMIT 20, 100" in safe.sql


def test_cte_allowed(guard: SQLGuard) -> None:
    sql = "WITH x AS (SELECT id FROM orders) SELECT * FROM x"
    safe = guard.validate(sql)
    assert "LIMIT 100" in safe.sql


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM orders",
        "UPDATE orders SET status='x'",
        "DROP TABLE orders",
        "INSERT INTO orders (id) VALUES (1)",
        "SELECT 1; DROP TABLE orders",
        "SELECT * FROM sqlite_master",
        "SELECT * FROM information_schema.tables",
        "SELECT load_file('/etc/passwd')",
        "SELECT load_extension('/tmp/evil.so')",
        "SELECT * FROM pragma_table_info('orders')",
        "SELECT * FROM orders FOR UPDATE",
        "SELECT * FROM orders INTO OUTFILE '/tmp/x'",
    ],
)
def test_rejected_sql(guard: SQLGuard, sql: str) -> None:
    with pytest.raises(SQLValidationError):
        guard.validate(sql)


def test_keywords_inside_strings_and_comments_are_ignored(guard: SQLGuard) -> None:
    safe = guard.validate(
        "SELECT * FROM orders -- 这里写 delete 只是注释\n"
        "WHERE status = 'delete' AND channel = 'update'"
    )
    assert "LIMIT 100" in safe.sql


def test_empty_and_non_integer_limit(guard: SQLGuard) -> None:
    with pytest.raises(SQLValidationError):
        guard.validate("   ")
    with pytest.raises(SQLValidationError):
        guard.validate("SELECT * FROM orders LIMIT ?")
