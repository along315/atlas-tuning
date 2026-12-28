"""在每仓独立隔离库中回归实例身份、账号维护、来源声明与可关联的最小化访问审计。"""

from concurrent.futures import ThreadPoolExecutor
import json
import re
import secrets
from threading import BoundedSemaphore
import time
from uuid import uuid4

from argon2 import PasswordHasher
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import access, core
from app.bootstrap import create_user, manage_account


def test_cookie_partition_and_legacy_cutover(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """借客户端和配置替身在同一浏览器模拟两个实例，检查升级隔离与退出，返回空，失败抛 AssertionError。"""
    previous = core.COOKIE
    token = client.cookies[previous]
    assert client.get("/api/auth/me").json()["role"] == "admin"
    new_password = secrets.token_urlsafe(24)
    with core.SessionLocal.begin() as session:
        create_user(session, "other-user", "独立运营", "operator", "shop-b", new_password)
    with monkeypatch.context() as isolated:
        isolated.setenv("ATLAS_INSTANCE_ID", "another-deployment")
        another = core.session_cookie()
        assert another != previous
        isolated.setattr(core, "COOKIE", another)
        isolated.setattr(access, "COOKIE", another)
        assert client.get("/api/auth/me").status_code == 401
        # 即使两个副本都能读到同一份恢复数据，也不能沿用别的命名空间或旧版未绑定的会话摘要。
        with core.SessionLocal() as session:
            assert session.get(core.LoginSession, core.session_digest(token)) is None
            assert session.get(core.LoginSession, core.digest(token)) is None
        response = client.post("/api/auth/login", json={"username": "other-user", "password": new_password})
        assert response.json()["shop_id"] == "shop-b" and response.status_code == 200
        assert previous in client.cookies and another in client.cookies
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/me").json()["shop_id"] == "shop-a"
    monkeypatch.setenv("ATLAS_INSTANCE_ID", "invalid deployment")
    with pytest.raises(ValueError, match="ATLAS_INSTANCE_ID"):
        core.session_cookie()


def test_account_lifecycle_and_last_admin(client: TestClient, session: Session) -> None:
    """以登录客户端和隔离会话验证角色、店铺、末位管理员与失效会话保护，返回空，失败抛 AssertionError。"""
    for shop, role in (("shop-b", "admin"), ("shop-a", "operator"), ("shop-a", "admin")):
        with pytest.raises(ValueError):
            manage_account(session, "admin-a", role, shop, "disable")
        session.rollback()
    assert client.get("/api/auth/me").status_code == 200
    password = secrets.token_urlsafe(24)
    create_user(session, "second", "备用负责人", "admin", "shop-a", password)
    session.commit()
    assert manage_account(session, "admin-a", "admin", "shop-a", "disable") == 1
    session.commit()
    assert client.get("/api/auth/me").status_code == 401
    assert manage_account(session, "admin-a", "admin", "shop-a", "enable") == 0
    session.commit()
    assert client.get("/api/auth/me").status_code == 401
    assert client.post("/api/auth/login", json={"username": "second", "password": password}).status_code == 200
    assert manage_account(session, "second", "admin", "shop-a", "revoke") == 1
    session.commit()
    assert client.get("/api/auth/me").status_code == 401
    assert client.post("/api/auth/login", json={"username": "second", "password": password}).status_code == 200
    create_user(session, "second", "备用负责人", "admin", "shop-a", secrets.token_urlsafe(24), True)
    session.commit()
    assert client.get("/api/auth/me").status_code == 401
    assert password not in json.dumps(list(session.scalars(select(core.AuditEvent.detail))))


def test_last_admin_concurrent_maintenance(session: Session) -> None:
    """传入临时数据库会话，并发停用同店两名管理员，返回空，丢失全部管理员或数据库冲突抛出异常。"""
    create_user(session, "reserve", "备用管理员", "admin", "shop-a", secrets.token_urlsafe(24))
    session.commit()

    def disable(username: str) -> bool:
        """用独立事务尝试停用字符串指定的管理员，返回操作是否生效，异常数据库错误向上传递。"""
        try:
            with core.SessionLocal.begin() as txn:
                manage_account(txn, username, "admin", "shop-a", "disable")
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as workers:
        changed = list(workers.map(disable, ("admin-a", "reserve")))
    assert sorted(changed) == [False, True]
    remaining = session.scalars(select(core.Account.username).where(
        core.Account.shop_id == "shop-a", core.Account.role == "admin", core.Account.enabled.is_(True))).all()
    assert len(remaining) == 1


def test_expiration_and_overloaded_verifier(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """使用客户端、隔离会话和验证槽替身检查过期与资源不足时的拒绝，返回空，失败抛 AssertionError。"""
    session.execute(update(core.LoginSession).values(expires=int(time.time()) - 1))
    session.commit()
    assert client.get("/api/auth/me").status_code == 401
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(access, "VERIFY_SLOTS", slots)
    with slots:
        response = client.post("/api/auth/login", json={"username": "operator-a", "password": secrets.token_hex(24)})
    assert response.status_code == 429 and response.headers["retry-after"] == "2"
    assert "set-cookie" not in response.headers


def test_changed_role_between_verification_and_issue(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session,
) -> None:
    """以客户端、校验替身及独立会话模拟校验期间发生角色调整，返回空，身份竞态放行抛 AssertionError。"""
    password = secrets.token_urlsafe(25)
    create_user(session, "pending", "调整岗位", "operator", "shop-a", password)
    session.commit()
    verify = PasswordHasher.verify

    def during_change(hasher: PasswordHasher, encoded: str, supplied: str) -> bool:
        """接收校验器、摘要和口令，先验证再调整角色，返回原布尔值，校验和数据库错误向上传递。"""
        valid = verify(hasher, encoded, supplied)
        with core.SessionLocal.begin() as other:
            other.execute(update(core.Account).where(core.Account.username == "pending").values(role="reviewer"))
        return valid

    monkeypatch.setattr(PasswordHasher, "verify", during_change)
    result = client.post("/api/auth/login", json={"username": "pending", "password": password})
    assert result.status_code == 401 and "set-cookie" not in result.headers
    assert client.get("/api/auth/me").json()["role"] == "admin"


def test_proxy_and_seed_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """按环境替身校验受信代理的合法范围和生产口令隔离，返回空，错误放行抛 AssertionError。"""
    for proxies in ("", "127.0.0.1", "10.81.0.2,2001:db8::/64"):
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", proxies)
        core.validate_config()
    for proxies in ("*", "0.0.0.0/0", "::/0", "not-an-address", "127.0.0.1,"):
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", proxies)
        with pytest.raises(ValueError, match="FORWARDED_ALLOW_IPS"):
            core.validate_config()


@pytest.mark.parametrize("legacy", (False, True))
def test_production_never_promotes_samples(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, legacy: bool,
) -> None:
    """用客户端、事务、配置替身及旧版布尔标记验证生产拒绝演示卷，返回空，错误放行抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_ENV", "production")
    # 只切换业务保护分支，数据库始终为测试会话，不连接正式数据库。
    core.validate_store(session)
    if legacy:
        for role, name in core.SAMPLE_ROLES.items():
            session.execute(update(core.Account).where(core.Account.role == role).values(name=name))
    else:
        session.add(core.AuditEvent(id="seed:" + core.PRODUCT, shop_id="shop-a", user_id="system:bootstrap",
                                    action="deployment.sample", resource=core.PRODUCT, detail={}))
    session.commit()
    with pytest.raises(ValueError):
        core.validate_store(session)
    monkeypatch.setattr(client.app.state, "store_checked", False)
    for path in ("/ready", "/health", "/api/auth/me"):
        response = client.get(path)
        assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
        if path == "/ready":
            assert response.json() == {"ready": False}


def test_authenticated_trace_chain(
    client: TestClient, other_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用两店客户端及环境替身核对浏览器隔离、服务追踪与拒绝查询，返回空，字段暴露或串店抛 AssertionError。"""
    trace = uuid4().hex
    key = secrets.token_urlsafe(36)
    headers = {"X-Atlas-Trace-ID": trace}
    browser = client.get("/api/auth/me", headers=headers)
    assert set(browser.json()) == {"user_id", "role", "name", "shop_id"}
    issued = browser.headers["x-atlas-trace-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", issued) and issued != trace
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([{
        "name": "atlas-advisor", "shop_id": "shop-a", "token": key}]))
    headers["Authorization"] = "Bearer " + key
    accepted = client.get("/api/auth/me", headers=headers)
    assert accepted.headers["X-Atlas-Trace-ID"] == trace and accepted.json()["role"] == "service"
    duplicated = client.get("/api/auth/me", headers=[*headers.items(), ("X-Atlas-Trace-ID", uuid4().hex)])
    assert duplicated.headers["X-Atlas-Trace-ID"] != trace
    sentinel = secrets.token_urlsafe(30)
    denied = client.get("/api/audit", headers=headers, params={"note": sentinel})
    assert denied.status_code == 403 and denied.headers["X-Atlas-Trace-ID"] == trace
    records = client.get("/api/audit", params={"trace_id": trace}).json()["items"]
    assert {row["action"] for row in records} == {"access.denied", "access.service"}
    event = next(row for row in records if row["action"] == "access.denied")
    assert event["detail"] == {"request_id": denied.headers["X-Request-ID"], "trace_id": trace,
                               "route": "/api/audit", "method": "GET", "status": 403}
    assert key not in json.dumps(records) and sentinel not in json.dumps(records)
    assert other_client.get("/api/audit", params={"trace_id": trace}).json()["items"] == []
    assert client.get("/api/audit", params={"trace_id": "invalid"}).status_code == 422


def test_outbound_trace_uses_authenticated_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """以 HTTP 传输替身验证跨线程的服务调用只传认证身份关联的编号，返回空，协议不符抛 AssertionError。"""
    token = secrets.token_urlsafe(36)
    trace = uuid4().hex
    actor = core.Actor("visitor-validation", "visitor", "shop-a", "验证访客", trace)
    monkeypatch.setenv("ATLAS_PEERS_JSON", json.dumps({
        "atlas-assets": {"shop-a": {"url": "https://assets.invalid", "token": token}}}))

    def capture(client: httpx.Client, method: str, url: str, **kwargs: object) -> httpx.Response:
        """读取 HTTP 客户端、方法、地址和选项，返回本地响应，凭据或追踪不配套抛 AssertionError。"""
        assert method == "GET" and url == "https://assets.invalid/api/search"
        assert kwargs["headers"]["Authorization"] == "Bearer " + token
        assert kwargs["headers"]["X-Atlas-Trace-ID"] == trace
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(httpx.Client, "request", capture)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(core.peer, "atlas-assets", actor, "GET", "/api/search",
                             headers={"x-atlas-trace-id": "outside"})
        assert future.result().status_code == 200


def test_callback_audit_never_waits_for_outer_writer(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """通过客户端、独立外层事务和凭据替身复核回调写锁降级，返回空，写锁或恢复异常抛断言。"""
    token = secrets.token_urlsafe(36)
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([
        {"name": "atlas-evals", "shop_id": "shop-a", "token": token}]))
    trace = uuid4().hex
    headers = {"Authorization": "Bearer " + token, "X-Atlas-Trace-ID": trace}
    # 模拟训练评测尚未提交时同店回调。业务读取可完成，独立写入无法取得同一 SQLite 的写锁。
    session.execute(update(core.Account).where(core.Account.id == "admin-a").values(enabled=True))
    first = client.get("/api/auth/me", headers=headers)
    assert first.status_code == 200 and first.headers["X-Atlas-Audit"] == "unavailable"
    session.rollback()
    resumed = client.get("/api/auth/me", headers=headers)
    assert resumed.status_code == 200 and "X-Atlas-Audit" not in resumed.headers
    records = client.get("/api/audit", params={"trace_id": trace}).json()["items"]
    assert len(records) == 1 and records[0]["action"] == "access.service"
    with core.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 20000
