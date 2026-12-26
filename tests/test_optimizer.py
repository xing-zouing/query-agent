from __future__ import annotations


def test_full_scan_index_suggestion(context) -> None:
    sql = "SELECT * FROM orders WHERE status='completed'"
    plan = context.executor.explain(sql)
    analysis = context.optimizer.analyze(sql, plan, duration_ms=120)
    assert "orders" in analysis.full_scan_tables
    assert any(item["table"] == "orders" and "status" in item["columns"]
               for item in analysis.index_suggestions)
    assert any("SELECT *" in item for item in analysis.rewrite_suggestions)


def test_existing_index_not_suggested(context) -> None:
    sql = "SELECT * FROM orders WHERE order_date >= '2025-01-01'"
    plan = context.executor.explain(sql)
    analysis = context.optimizer.analyze(sql, plan)
    suggestions = [
        item for item in analysis.index_suggestions
        if item["table"] == "orders" and "order_date" in item["columns"]
    ]
    assert suggestions == []
