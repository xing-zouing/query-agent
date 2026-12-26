from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

def test_health_and_meta(client: TestClient) -> None:
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["business_db"]["tables"] >= 8
    assert body["llm_mode"] == "mock"

    meta = client.get("/api/meta")
    assert meta.status_code == 200
    assert meta.json()["examples"]

    templates = client.get("/api/templates")
    assert templates.status_code == 200
    assert templates.json()["templates"]
    assert templates.json()["template_first"] is True


def test_data_query_and_cache(client: TestClient) -> None:
    payload = {"message": "统计 2025 年各大区的销售额并排序", "user_id": "api-test"}
    response = client.post("/api/chat", json=payload)
    assert response.status_code == 200
    body = response.json()
    assert body["intent"]["intent"] == "data_query"
    assert body["sql"] and body["columns"]
    assert body["row_count"] == 6
    assert body["cache"]["hit"] is False
    assert body["cache"].get("stored") is True
    assert body["analysis"] is not None
    # Mock 模式没有 LLM 做模板选择，走确定性 Mock SQL 流水线
    assert body["template"] is None

    paraphrase = client.post(
        "/api/chat",
        json={"message": "2025年各区域销售额排名", "user_id": "api-test"},
    )
    assert paraphrase.status_code == 200
    assert paraphrase.json()["cache"]["hit"] is True

    different = client.post(
        "/api/chat",
        json={"message": "2025年各品类销售额", "user_id": "api-test"},
    )
    assert different.status_code == 200
    assert different.json()["cache"]["hit"] is False


def test_knowledge_query(client: TestClient) -> None:
    response = client.post(
        "/api/chat",
        json={"message": "公司的退款政策是什么？", "user_id": "api-kb"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"]["intent"] == "knowledge_qa"
    assert body["citations"]
    assert "退款" in body["answer"]


def test_metrics_and_cache_stats(client: TestClient) -> None:
    metrics = client.get("/api/metrics").json()
    assert metrics["overall"]["requests"] >= 3
    assert metrics["cache"]["entries"] >= 1

    entries = client.get("/api/cache/entries?limit=5").json()["entries"]
    assert entries


def test_sql_analyze_and_guard(client: TestClient) -> None:
    response = client.post(
        "/api/sql/analyze",
        json={"sql": "SELECT * FROM orders WHERE status='completed'"},
    )
    assert response.status_code == 200
    body = response.json()
    assert "LIMIT 500" in body["sql"]
    assert body["analysis"]["full_scan_tables"]

    rejected = client.post("/api/sql/analyze", json={"sql": "DELETE FROM orders"})
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "sql_rejected"


def test_kb_endpoints(client: TestClient) -> None:
    search = client.get("/api/kb/search", params={"q": "GMV"})
    assert search.status_code == 200
    assert search.json()["results"]

    stats = client.get("/api/kb/stats").json()
    assert stats["chunks"] > 20


def test_session_history(client: TestClient) -> None:
    response = client.post(
        "/api/chat",
        json={"message": "你好", "user_id": "api-history", "session_id": "s_testhistory"},
    )
    assert response.status_code == 200
    history = client.get("/api/sessions/s_testhistory", params={"user_id": "api-history"})
    assert history.status_code == 200
    messages = history.json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
