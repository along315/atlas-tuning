"""验证身份不受正文和外来站点控制，凭据有明确的失效边界。"""
import json
import secrets

from fastapi.testclient import TestClient
from sqlalchemy import update

from app.core import Account, COOKIE, SessionLocal


def test_isolation(client: TestClient, other_client: TestClient, visitor_client: TestClient) -> None:
    """传入两店与访客客户端，验证身份和审计隔离。无返回，隔离失效抛断言异常。"""
    assert client.get("/api/auth/me", params={"shop_id": "shop-b"}).json()["shop_id"] == "shop-a"
    assert other_client.get("/api/auth/me").json()["shop_id"] == "shop-b"
    assert visitor_client.get("/api/audit").status_code == 403
    assert all(item["user_id"] != "admin-b" for item in client.get("/api/audit").json()["items"])


def test_revoke(client: TestClient) -> None:
    """验证管理员 TestClient 登出后旧凭据不可再用。无返回，无效时抛断言异常。"""
    token = client.cookies[COOKIE]
    assert client.post("/api/auth/logout").status_code == 200
    client.cookies.set(COOKIE, token)
    assert client.get("/api/auth/me").status_code == 401


def test_account_disabled(client: TestClient) -> None:
    """传入已登录客户端，禁用账号后立即失效，无返回，异常为断言失败。"""
    with SessionLocal.begin() as db:
        db.execute(update(Account).where(Account.username == "admin-a").values(enabled=False))
    assert client.get("/api/auth/me").status_code == 401


def test_cross_origin(client: TestClient) -> None:
    """传入已登录客户端，拒绝跨站写入且不更改现有身份。无返回，异常为断言失败。"""
    assert client.post("/api/auth/logout", headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.get("/api/auth/me").status_code == 200


def test_service_identity(client: TestClient, monkeypatch) -> None:
    """使用管理员客户端和 pytest 环境替换验证服务凭据优先，无返回，异常为断言失败。"""
    key = secrets.token_urlsafe(36)
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([{"name": "peer", "token": key, "shop_id": "shop-b"}]))
    response = client.get("/api/auth/me", headers={"Authorization": "Bearer " + key})
    assert response.json() == {"role": "service", "name": "peer", "user_id": "service:peer", "shop_id": "shop-b"}
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer invalid"}).status_code == 401


def test_no_echo(client: TestClient) -> None:
    """验证 TestClient 的校验错误不回显口令，无返回，失败抛断言异常。"""
    sentinel = secrets.token_hex(16)
    response = client.post("/api/auth/login", json={"password": sentinel})
    assert response.status_code == 422 and sentinel not in response.text
