from __future__ import annotations

from fastapi.testclient import TestClient


def _login(client: TestClient, username: str, password: str) -> str:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()["token"]


def test_admin_login_and_me(client: TestClient) -> None:
    token = _login(client, "admin", "test-admin-pass")
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["username"] == "admin"
    assert me.json()["role"] == "admin"


def test_bad_password(client: TestClient) -> None:
    response = client.post(
        "/api/auth/login", json={"username": "admin", "password": "wrong-password"}
    )
    assert response.status_code == 401


def test_viewer_cannot_write(client: TestClient, context) -> None:
    context.auth.upsert_user("viewer_test", "viewer-pass-123", "viewer")
    token = _login(client, "viewer_test", "viewer-pass-123")
    response = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": "把订单 SO20250100001 标记为已取消"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"]["intent"] == "data_update"
    assert body["write_proposal"] is None
    assert "查询权限" in body["answer"]


def test_anonymous_write_requires_login(client: TestClient) -> None:
    response = client.post(
        "/api/chat",
        json={"message": "把订单 SO20250100001 标记为已取消"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"]["intent"] == "data_update"
    assert body["write_proposal"] is None
    assert "登录" in body["answer"]


def test_token_required_for_write_confirm(client: TestClient) -> None:
    response = client.post(
        "/api/write/confirm", json={"proposal_id": "wp_does_not_exist"}
    )
    assert response.status_code == 401


def test_authenticated_session_history_is_scoped_to_owner(client, context) -> None:
    context.auth.upsert_user("user_owner", "owner-pass-123", "viewer")
    context.auth.upsert_user("user_reader", "reader-pass-123", "viewer")
    owner_token = _login(client, "user_owner", "owner-pass-123")
    reader_token = _login(client, "user_reader", "reader-pass-123")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    reader_headers = {"Authorization": f"Bearer {reader_token}"}
    payload = {"message": "你好", "session_id": "session-scope-test"}
    assert client.post("/api/chat", headers=owner_headers, json=payload).status_code == 200
    url = "/api/sessions/session-scope-test"
    assert len(client.get(url, headers=owner_headers).json()["messages"]) == 2
    assert client.get(url, headers=reader_headers).json()["messages"] == []
    assert client.delete(url, headers=reader_headers).json()["deleted"] == 0


def test_login_failure_throttle(client: TestClient) -> None:
    for _ in range(5):
        response = client.post(
            "/api/auth/login",
            json={"username": "throttle_probe", "password": "wrong-password"},
        )
        assert response.status_code == 401
    blocked = client.post(
        "/api/auth/login",
        json={"username": "throttle_probe", "password": "wrong-password"},
    )
    assert blocked.status_code == 429
