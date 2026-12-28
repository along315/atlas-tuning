"""验证身份不受正文和外来站点控制，凭据有明确的失效边界。"""
import json
import os
import secrets

import pytest
from argon2 import PasswordHasher

from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import access
from app.core import (
    Account, COOKIE, LoginSession, SessionLocal, engine, secure_cookie, service_allowed, validate_config,
)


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


def test_service_identity(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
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


@pytest.mark.parametrize("change", ["disable", "reset"])
def test_login_rechecks_account(client: TestClient, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    """借 TestClient、pytest 替换器与变更类型 str 模拟校验中并行禁用或改密，无返回，失败抛 AssertionError。"""
    password = secrets.token_urlsafe(32)
    username = "parallel-check"
    with SessionLocal.begin() as txn:
        txn.add(Account(id=username, username=username, name=username, shop_id="shop-a", role="operator",
                        password_hash=access.hasher.hash(password)))
    verify = PasswordHasher.verify
    changes = {"enabled": False} if change == "disable" else {"password_hash": access.hasher.hash(secrets.token_urlsafe(32))}
    committed = []

    def change_during_verify(self: PasswordHasher, stored: str, supplied: str) -> bool:
        """接收哈希器、已有摘要和待验密码字符串，独立提交身份变更后返回校验布尔值，校验或写库异常透传。"""
        verified = verify(self, stored, supplied)
        # 精确插入第二个已提交事务，不依赖调度延迟或随机线程切换。
        with SessionLocal.begin() as other:
            assert other.execute(update(Account).where(Account.id == username).values(**changes)).rowcount == 1
        committed.append(True)
        return verified

    monkeypatch.setattr(PasswordHasher, "verify", change_during_verify)
    original_cookie = client.cookies[COOKIE]
    result = client.post("/api/auth/login", json={"username": username, "password": password})
    assert committed == [True] and result.status_code == 401
    assert "set-cookie" not in result.headers and client.cookies[COOKIE] == original_cookie
    with SessionLocal() as txn:
        assert txn.scalar(select(LoginSession).where(LoginSession.user_id == username)) is None


def test_explicit_origins_and_cookie(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """传入 TestClient 与环境替换器，验证来源白名单、重复请求头及浏览器会话保持，无返回，失败抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_ORIGINS", "https://console.invalid")
    bad_headers = [
        [("Origin", "http://testserver")],
        [("Origin", "null")],
        [("Origin", "https://console.invalid"), ("Origin", "https://other.invalid")],
        [("Origin", "https://console.invalid"), ("Sec-Fetch-Site", "cross-site")],
        [("Referer", "https://other.invalid/form")],
        [("Sec-Fetch-Site", "same-site")],
    ]
    for headers in bad_headers:
        response = client.post("/api/auth/logout", headers=headers)
        assert response.status_code == 403
        assert response.headers.get("x-request-id") and response.headers["cache-control"] == "no-store"
    assert client.get("/api/auth/me").status_code == 200
    assert client.post("/api/auth/logout", headers={"Origin": "https://console.invalid"}).status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_credential_rotation_and_ambiguity(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """使用 TestClient 与 pytest 环境替换器核对令牌轮换、歧义拒绝和 Cookie 优先级，无返回，失败抛 AssertionError。"""
    tokens = [secrets.token_urlsafe(36), secrets.token_urlsafe(36)]
    entries = [{"name": "atlas-harness", "shop_id": "shop-b", "token": token} for token in tokens]
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps(entries))
    validate_config()
    headers = [("Authorization", "Bearer " + value) for value in tokens]
    for header in headers:
        assert client.get("/api/auth/me", headers=[header]).json()["shop_id"] == "shop-b"
        assert client.get("/api/audit", headers=[header]).status_code == 403
        assert client.post("/api/auth/logout", headers=[header]).status_code == 403
    assert client.get("/api/auth/me", headers=headers).status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": ""}).status_code == 401
    assert client.get("/api/auth/me").json()["shop_id"] == "shop-a"
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps(entries[1:]))
    assert client.get("/api/auth/me", headers=headers[:1]).status_code == 401
    assert client.get("/api/auth/me", headers=headers[1:]).status_code == 200
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([entries[0], dict(entries[0], shop_id="shop-a")]))
    failed = client.get("/api/auth/me", headers=headers[:1])
    assert failed.status_code == 503 and tokens[0] not in failed.text


def test_service_policy() -> None:
    """无参数，核对跨仓方法、精确路径、媒体范围、导出用途及默认拒绝，无返回，失败抛 AssertionError。"""
    permissions = [
        ("atlas-harness", "atlas-agentsafety", "POST", "/api/check"),
        ("atlas-gateway", "atlas-agentsafety", "POST", "/api/check"),
        ("atlas-tuning", "atlas-conversations", "GET", "/api/exports/sharegpt"),
        ("atlas-coach", "atlas-conversations", "GET", "/api/knowledge/article-1"),
        ("atlas-advisor", "atlas-evals", "POST", "/api/cases"),
        ("atlas-evals", "atlas-harness", "POST", "/api/runs"),
        ("atlas-studio", "atlas-gateway", "POST", "/api/v1/chat/completions"),
        ("atlas-evals", "atlas-advisor", "POST", "/api/chat"),
        ("atlas-clips", "atlas-assets", "POST", "/api/assets/import"),
        ("atlas-harness", "atlas-assets", "GET", "/api/media/asset-1"),
        ("atlas-advisor", "atlas-assets", "HEAD", "/api/media/asset-1"),
        ("atlas-gateway", "atlas-tuning", "POST", "/api/preview"),
        ("atlas-evals", "atlas-tuning", "POST", "/api/compare"),
    ]
    for caller, target, method, path in permissions:
        assert service_allowed(caller, target, method, path)
        assert not service_allowed(caller, target, "DELETE", path)
        assert not service_allowed(caller, target, method, path + "/extra")
        assert not service_allowed("unknown", target, method, path)
        assert not service_allowed(caller, "unknown", method, path)
    for caller in ("P01", "P03", "P04", "P05", "P06", "P07", "P08", "P09", "P10"):
        for fmt in ("sharegpt", "alpaca", "openai", "dpo"):
            assert not service_allowed(caller, "atlas-conversations", "GET", "/api/exports/" + fmt)
    assert not service_allowed("atlas-gateway", "atlas-tuning", "POST", "/api/compare")
    assert not service_allowed("atlas-coach", "atlas-assets", "GET", "/api/media/asset-1")


def test_invalid_service_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """使用 pytest 环境替换器检查入站和出站配置的启动校验及错误脱敏，无返回，失败抛 AssertionError。"""
    token = secrets.token_urlsafe(36)
    entry = {"name": "atlas-advisor", "shop_id": "shop-a", "token": token}
    malformed = [
        {}, [None], [dict(entry, name="")], [dict(entry, shop_id=7)], [dict(entry, token="short")],
        [dict(entry, token=token + " ")], [dict(entry, name="x" * 101)], [dict(entry, unexpected="field")],
        [entry, dict(entry, shop_id="shop-b")],
    ]
    for value in malformed:
        monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps(value))
        with pytest.raises(ValueError) as error:
            validate_config()
        assert token not in str(error.value)
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([entry]))
    monkeypatch.setenv("ATLAS_ALLOW_HTTP_PEERS", "0")
    target = {"url": "https://atlas.invalid", "token": secrets.token_urlsafe(36)}
    for invalid in [dict(target, url="http://atlas.invalid"), dict(target, url="https://user@atlas.invalid"),
                    dict(target, url="https://atlas.invalid:99999"), dict(target, token=token), None]:
        monkeypatch.setenv("ATLAS_PEERS_JSON", json.dumps({"atlas-assets": {"shop-a": invalid}}))
        with pytest.raises(ValueError) as error:
            validate_config()
        assert token not in str(error.value)
    monkeypatch.setenv("ATLAS_ALLOW_HTTP_PEERS", "1")
    target["url"] = "http://atlas.invalid"
    monkeypatch.setenv("ATLAS_PEERS_JSON", json.dumps({"atlas-assets": {"shop-a": target}}))
    validate_config()


def test_safe_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """借 pytest 环境替换器验证离线测试配置和生产安全开关。无返回，失效时抛 AssertionError。"""
    assert os.getenv("ATLAS_LLM_MODE") == "offline" and os.getenv("ATLAS_ENV") == "test"
    assert "STUDIO_CHECKPOINT_URL" not in os.environ and "OPENAI_API_KEY" not in os.environ
    assert engine.hide_parameters and not secure_cookie()
    for key in ("ATLAS_ALLOW_HTTP_PEERS", "ATLAS_SECURE_COOKIE", "ATLAS_BOOTSTRAP_SCHEMA"):
        with monkeypatch.context() as context:
            context.setenv(key, "false")
            with pytest.raises(ValueError):
                validate_config()
    monkeypatch.setenv("ATLAS_ENV", "production")
    with pytest.raises(ValueError):
        secure_cookie()
    monkeypatch.setenv("ATLAS_SECURE_COOKIE", "1")
    assert secure_cookie()
    with pytest.raises(ValueError, match="PostgreSQL"):
        validate_config()


def test_db_error_redaction(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """使用 TestClient、pytest 替换器和日志夹具核对驱动出错时的响应与记录，无返回，失效抛 AssertionError。"""
    sentinel = secrets.token_urlsafe(36)

    def fail_rate(session: Session, key: str, now: int, limit: int) -> None:
        """模拟限流写入异常，参数为 Session、摘要 str、时间与限额 int，无返回，必抛 IntegrityError。"""
        raise IntegrityError("INSERT " + sentinel, {"parameter": sentinel}, ValueError(sentinel))

    monkeypatch.setattr(access, "check_rate", fail_rate)
    result = client.post("/api/auth/login", json={"username": "synthetic", "password": sentinel})
    assert result.status_code == 503 and result.headers["x-request-id"] in caplog.text
    assert sentinel not in result.text and sentinel not in caplog.text
