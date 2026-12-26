from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import text


def _login(client: TestClient, username: str, password: str) -> str:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _find_completed_order(context) -> tuple[str, str]:
    with context.executor.engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT order_no, status FROM orders "
                "WHERE status = 'completed' ORDER BY id LIMIT 1"
            )
        ).first()
    assert row is not None
    return str(row[0]), str(row[1])


def test_write_proposal_confirm_and_versioning(client: TestClient, context) -> None:
    context.auth.upsert_user("editor_test", "editor-pass-123", "editor")
    editor_token = _login(client, "editor_test", "editor-pass-123")
    admin_token = _login(client, "admin", "test-admin-pass")
    headers = {"Authorization": f"Bearer {editor_token}"}

    order_no, original_status = _find_completed_order(context)
    new_status = "cancelled" if original_status != "cancelled" else "completed"

    # 准备一条依赖 orders 表的缓存，写操作后必须失效
    versions_before = context.version_manager.snapshot(["orders"])
    cache_id = context.cache.store(
        question=f"订单 {order_no} 状态查询缓存",
        category="sales",
        sql=f"SELECT order_no, status FROM orders WHERE order_no = '{order_no}'",
        columns=["order_no", "status"],
        rows=[[order_no, original_status]],
        row_count=1,
        truncated=False,
        tables=["orders"],
        table_versions=versions_before,
    )
    assert cache_id

    message = f"把订单 {order_no} 标记为{'已取消' if new_status == 'cancelled' else '已完成'}"
    proposal_response = client.post(
        "/api/chat", headers=headers, json={"message": message}
    )
    assert proposal_response.status_code == 200, proposal_response.text
    proposal_body = proposal_response.json()
    assert proposal_body["intent"]["intent"] == "data_update"
    proposal = proposal_body["write_proposal"]
    assert proposal is not None
    assert proposal["action"] == "update_order_status"
    assert proposal["params"]["order_no"] == order_no
    assert proposal["params"]["status"] == new_status
    assert "UPDATE orders" in proposal["preview_sql"]
    assert proposal["target_table"] == "orders"
    assert proposal["target_field"] == "status"

    confirm = client.post(
        "/api/write/confirm",
        headers=headers,
        json={"proposal_id": proposal["id"]},
    )
    assert confirm.status_code == 200, confirm.text
    result = confirm.json()
    assert result["status"] == "success"
    assert result["affected_rows"] == 1
    assert result["before"]["status"] == original_status
    assert result["after"]["status"] == new_status
    assert result["table_versions"]["orders"] > versions_before["orders"]

    with context.executor.engine.connect() as conn:
        current = conn.execute(
            text("SELECT status FROM orders WHERE order_no = :no"),
            {"no": order_no},
        ).scalar()
    assert current == new_status

    # 表版本变化后，旧缓存不能复用
    assert context.cache.lookup(f"订单 {order_no} 状态查询缓存", "sales") is None

    # 重复确认应被拒绝
    again = client.post(
        "/api/write/confirm",
        headers=headers,
        json={"proposal_id": proposal["id"]},
    )
    assert again.status_code == 409

    # 审计日志
    audit = client.get(
        "/api/write/audit?limit=10",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert audit.status_code == 200
    assert any(item["action_name"] == "update_order_status" for item in audit.json()["items"])


def test_stale_proposal_rejected(client: TestClient, context) -> None:
    context.auth.upsert_user("editor_stale", "editor-pass-123", "editor")
    token = _login(client, "editor_stale", "editor-pass-123")
    headers = {"Authorization": f"Bearer {token}"}
    order_no, original_status = _find_completed_order(context)
    target_status = "cancelled" if original_status != "cancelled" else "completed"

    proposal = client.post(
        "/api/chat",
        headers=headers,
        json={"message": f"把订单 {order_no} 标记为{'已取消' if target_status == 'cancelled' else '已完成'}"},
    ).json()["write_proposal"]
    assert proposal

    # 模拟另一个人修改了同一行订单状态（行级冲突）
    with context.write_service.business_engine.begin() as conn:
        conn.execute(
            text("UPDATE orders SET status = 'pending' WHERE order_no = :no"),
            {"no": order_no},
        )

    confirm = client.post(
        "/api/write/confirm",
        headers=headers,
        json={"proposal_id": proposal["id"]},
    )
    assert confirm.status_code == 409
    assert "失效" in confirm.json()["error"]["message"] or "修改" in confirm.json()["error"]["message"]


def test_different_product_proposals_do_not_conflict(client: TestClient, context) -> None:
    context.auth.upsert_user("editor_products", "editor-pass-123", "editor")
    token = _login(client, "editor_products", "editor-pass-123")
    headers = {"Authorization": f"Bearer {token}"}
    products = list(context.write_registry.filter_values.get("product") or [])[:2]
    assert len(products) == 2

    proposals = []
    for index, product in enumerate(products):
        response = client.post(
            "/api/chat",
            headers=headers,
            json={"message": f"把{product}价格调整为 {100000 + index}"},
        )
        proposal = response.json()["write_proposal"]
        assert proposal is not None, response.text
        proposals.append(proposal)

    # 第一个写会递增 products 表版本；第二个提案的目标行没变，仍应允许执行
    for proposal in proposals:
        confirm = client.post(
            "/api/write/confirm",
            headers=headers,
            json={"proposal_id": proposal["id"]},
        )
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["status"] == "success"


def test_product_price_proposal_warns_when_order_no_present(
    client: TestClient, context
) -> None:
    context.auth.upsert_user("editor_price", "editor-pass-123", "editor")
    token = _login(client, "editor_price", "editor-pass-123")
    headers = {"Authorization": f"Bearer {token}"}
    product = (context.write_registry.filter_values.get("product") or ["数据中台"])[0]
    response = client.post(
        "/api/chat",
        headers=headers,
        json={"message": f"将SO20250100001{product}价格改为300"},
    )
    body = response.json()
    proposal = body["write_proposal"]
    assert proposal["action"] == "update_product_price"
    assert proposal["target_table"] == "products"
    assert proposal["target_field"] == "unit_price"
    assert proposal["warnings"]
    assert "order_items.unit_price" in proposal["warnings"][0]

    rejected = client.post(
        "/api/write/reject",
        headers=headers,
        json={"proposal_id": proposal["id"]},
    )
    assert rejected.status_code == 200


def test_zero_price_rejected_with_validation_message(
    client: TestClient, context
) -> None:
    context.auth.upsert_user("editor_zero", "editor-pass-123", "editor")
    token = _login(client, "editor_zero", "editor-pass-123")
    headers = {"Authorization": f"Bearer {token}"}
    product = (context.write_registry.filter_values.get("product") or ["数据中台"])[0]
    response = client.post(
        "/api/chat",
        headers=headers,
        json={"message": f"把{product}价格调整为 0"},
    )
    body = response.json()
    assert body["write_proposal"] is None
    assert "不能小于" in str(body.get("error") or body.get("answer"))


def test_write_action_rules(context) -> None:
    registry = context.write_registry
    product = (context.write_registry.filter_values.get("product") or ["数据中台"])[0]
    price = registry.rule_select(f"把{product}的价格调整为 300000")
    assert price is not None and price.action == "update_product_price"
    assert price.params["price"] == 300000

    stock = registry.rule_select(f"把{product}的库存增加 10")
    assert stock is not None and stock.action == "update_product_stock"
    assert stock.params["mode"] == "increase"

    customer = (context.write_registry.filter_values.get("customer") or ["互联网企业01"])[0]
    level = registry.rule_select(f"把客户{customer}的等级改为 A 级")
    assert level is not None and level.action == "update_customer_level"
    assert level.params["level"] == "A"
